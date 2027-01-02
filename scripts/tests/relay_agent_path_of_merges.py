#!/usr/bin/env python3
"""THE WHOLE PATH OF MERGES, from an empty estate to the R1 gate, one VM agent and back, on a scratch copy (relay issue 1051).

    python3 scripts/tests/relay_agent_path_of_merges.py [--part 1/2] [--jobs N] [--list] [--only PATTERN]

WHY. `script-tests` has to be green on every commit of main, or no host release is published
(.gitea/workflows/relay-agent-host-release.yaml), and the path from nothing to the gate is a chain of merges, each of
which changes the committed files. A test that takes "nothing is switched on yet" for the state of the tree turns red
with the first of them. So this program MAKES the merges, one commit after another, in the order of
docs/runbooks/relay-agent-automation.md, and after each one runs every relay-agent test and every `check` of its tools
on that commit. Nothing is reached: the values a host, a registry or the cluster would give are invented here.

THE STEPS are `PATH` below. Each is one merged pull request, made as it is made in reality: what the automation proposes
is proposed by its own code (scripts/relay_agent_plan_review.py), and refused by it too, so a step the automation would
not offer at that point stops the path here; what a person changes is that one change, and the renderings that CI adds.

A TEST IS NOT RUN TWICE ON THE SAME FILES. Every test runs on the first commit. Its result is a function of the files it
reads, and the file system says which those are: the access time of every file is put back before a run and looked at
after it (`Clone`), for any program in any language. A test is run again when one of them changed, and always when it asks
the history. A file that came or went concerns a test that listed the directory, that read git's index, or that read a
file which has the name in it. Where the file system keeps no access times every test runs after every step.
Tests run side by side, and only a run that has ended can save another one. So the steps after which the files of the first run
are the same make a group, and one of them goes first (`Tests._groups`).
`--part N/M` takes the Nth of M shares of the tests, along the whole path.

NOR IS A SHELL TEST STARTED TWICE that a module starts in the one form which is known to ask for its end (`scripts_of`): that is
its run, and it is proved: the module is red when that test did not say ok, because it was skipped for example, and when the bash
that it finds (`BASH`) did not end the script with 0. Every other one runs by itself, also when a module starts it in another form.
The log and a red module name the scripts, and `--only` finds the module by them.

THE SHORT WAY. Some files this work shares with the rest of the repository (`COMMON`), and the path changes only lines there
that have its name, relay_agent or relay-agent, and one more: the release in the hub's file, which it sets by itself whatever stands
there. What Relay's hub calls that way for every agent of its own does not count (`OURS`), or each new image of the hub would.
So a pull request has no part of the path in it when it changes no other file of
this work, and touches no line of those with the name in it, in a key, a list entry or a recipe above it, or in a line under it.
Then every merge is still made, and each part runs its share of the tests after the last one alone. On the tree as it is they run
for the same pull request in the offline check, and those of `NEIGHBOURS` in script-tests. The log of each part says what it left out.
It is the name that counts, and not whose line it is. The reviewers' owner-only list has entries for this work without it, and a
change of one is tested the short way. The tests that ask whether that list is complete run on the last commit too.
`short_way` decides by the changed files, and everything that it cannot read or does not know is tested whole. A commit of
main always is: a push to main ends the run of the one before it, so its run is the only one that speaks for both. So is a
run without `--part`.

IT IS NOT PART OF `script-tests` NOR OF THE OFFLINE CHECK (its name does not start with test_): it takes minutes.
.gitea/workflows/relay-agent-path-of-merges.yaml runs it when a file of this work changes.
scripts/tests/test_relay_agent_automation_index.py compares PATH with the list of human acts.
"""
import argparse
import ast
import concurrent.futures
import contextlib
import datetime
import fnmatch
import hashlib
import importlib
import json
import os
import pathlib
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
for place in (ROOT / "scripts", ROOT / "scripts/tests"):
    sys.path.insert(0, str(place))
import relay_agent_approval as approval  # noqa: E402
import relay_agent_forge_key as forge_key  # noqa: E402
import relay_agent_guest_units as guest_units  # noqa: E402
import relay_agent_host_facts as host_facts  # noqa: E402
import relay_agent_plan_review as review  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402
import relay_agent_site as site  # noqa: E402
import relay_agent_unset as unset  # noqa: E402
import relay_guest_release as made  # noqa: E402

FLUX = "kubernetes/apps/clusters/ai/{}.yaml"
SITE = site.INPUTS
HOSTS = ("ai-node1", "ai-node2", "ai-node3")
HOST_VARS = "ansible/host_vars/{}.yml"
SWITCHES = ("vnet_dns", "outer_filter", "sdn_guard", "build_seed")
GATE_JOB = "kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml"
PLAN_REVIEW = ".gitea/workflows/relay-agent-plan-review.yaml"
PROVISION = "kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml"
NAMESPACES = "kubernetes/apps/relay-agent-iac/namespaces.yaml"
APPROVAL_RULE = "kubernetes/apps/relay-agent-iac/approval-admission.yaml"
TEARDOWN_VM = "kubernetes/apps/relay-agent-iac/teardown/vm/kustomization.yaml"
MODULES = ("sdn", "firewall", "template", "pool")
# The controller of ADR 0052 and its no-op proof (docs/runbooks/tofu-controller.md): on main, and suspended until step 3 there.
PROOF = "kubernetes/apps/tofu-controller-proof/{}.yaml"
APPLIER = ("tofu-controller", "tofu-controller-proof")
CONDITIONS = "docs/runbooks/relay-agent-applier.md"
# The unit that guards the applier's namespaces is the first of the path after their source, where the tree has it.
GUARDED = ("relay-agent-guards",) if (ROOT / FLUX.format("relay-agent-guards")).is_file() else ()
# What the order needs and the tree does not have yet. With a line here the path is green and still not the whole one.
MISSING = () if (ROOT / FLUX.format("relay-agent-source")).is_file() else (
    "condition 8 of ADR 0052, before \"the units and the switches of the hosts\": the unit relay-agent-source, which verifies the "
    "forge's signature, and the pull request with the forge's public key",)
NOW = datetime.datetime(2026, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
LATER = "v1.3.0"  # a relay release after the made-up one that the hub, the VM image and its agent are of at first, with the same guest

# What copies the parity probe out of a relay repository, while the probe is a file here and not one of the relay release.
PROBE_TOOL = "relay_agent_parity_probe"
# The lock file of another module, for the same provider and constraint: what the lock job writes looks like it.
LOCK = "kubernetes/infra/agent-nodes/.terraform.lock.hcl"


class Stuck(Exception):
    """The path does not go on: the automation does not offer this step, or a tool refuses the tree."""


def command(where, *args, env=None):
    done = subprocess.run([str(arg) for arg in args], cwd=where, capture_output=True, text=True, timeout=300, env=env,
                          encoding="utf-8", errors="replace")
    if done.returncode != 0:
        raise Stuck(f"{' '.join(str(arg) for arg in args[:6])}: exit {done.returncode}\n{done.stdout}{done.stderr}")
    return done.stdout.strip()


def with_its_agent(artifact):
    """What `images` and `part` find of the release whose guest artifact is in that directory: its VM agent, the installer, and what the
    installer says of a VM site."""
    release = guest_units.Artifact(artifact)
    images = {name: "sha256:" + digit * 64 for name, digit in zip(guest_units.AGENT_IMAGES, "ab")}
    agent = guest_units.reference(guest_units.AGENT_IMAGES[0], images[guest_units.AGENT_IMAGES[0]])
    # As in reality, every release has a runtime of its own, and the digest of it is not that of the commit, which `installer_of` writes.
    part = made.part(release.version, release.commit, agent, guest_units.turn_driver(release),
                     hashlib.sha256(f"the runtime of {release.commit}".encode()).hexdigest())
    for name, said in ((guest_units.IMAGES, images), (guest_units.PART, part)):
        (artifact / name).write_text(runtime.pretty(said), encoding="utf-8")


class Estate:
    """The repository's main in a scratch directory. A merge is a commit, and origin/main moves with it."""

    def __init__(self, directory):
        self.root, self.elsewhere = directory / "main", directory
        self.root.mkdir(parents=True)
        for rel in command(ROOT, "git", "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0"):
            source = ROOT / rel
            if rel and (source.is_file() or source.is_symlink()):
                (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, self.root / rel, follow_symlinks=False)
        self.git("init", "--quiet", "--initial-branch", "main")
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false"),
                           ("tag.gpgsign", "false"), ("core.autocrlf", "false"), ("gc.auto", "0")):
            self.git("config", key, value)
        self.tags, self.key, self.facts, self.image = [], None, None, "none"

    def git(self, *args):
        return command(self.root, "git", *args)

    def tool(self, name, *args):
        return command(self.root, sys.executable, "-B", f"scripts/{name}.py", *args)

    def read(self, rel):
        return (self.root / rel).read_text(encoding="utf-8")

    def write(self, rel, text):
        (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.root / rel).write_bytes(text.encode("utf-8"))

    def put(self, rel, pattern, value, times=1):
        """Replace the group `v` of PATTERN, which matches TIMES times."""
        text, spans = self.read(rel), []
        for match in re.finditer(pattern, text):
            spans.append(match.span("v"))
        if len(spans) != times:
            raise Stuck(f"{rel}: {pattern!r} is there {len(spans)} times, not {times}")
        for start, end in reversed(spans):
            text = text[:start] + value + text[end:]
        self.write(rel, text)

    def merge(self, title):
        """The pull request is merged, with what CI rendered into it. False when it changed nothing."""
        self.tool("relay_agent_site", "render")
        self.tool("relay_agent_runtime", "render")
        self.git("add", "--all")
        if not self.git("status", "--porcelain"):
            return False
        self.git("commit", "--quiet", "--message", title)
        self.git("update-ref", "refs/remotes/origin/main", "main")
        return True

    def commit(self):
        return self.git("rev-parse", "HEAD")

    # ---- what the owner or the operator changes, by one pull request ----

    def suspend(self, name, value):
        self.put(FLUX.format(name), r"(?m)^  suspend: (?P<v>true|false)$", value)
        looking = {"relay-agent-release": PLAN_REVIEW, "relay-agent-pairing": runtime.LOOKING["pairing"]}.get(name)
        if looking:
            self.looks(looking, value == "false")

    def looks(self, workflow, on):
        """The workflow that asks a unit, or for what a switch needs, has its schedule while that is on."""
        self.write(workflow, runtime.schedule(self.read(workflow), on))

    def proof(self, pin, approval_):
        """The pin and the approval of the applier's no-op proof."""
        self.put(PROOF.format("source"), r"(?m)^    commit: (?P<v>\S+)", f'"{pin}"')
        self.put(PROOF.format("terraform"), r'(?m)^  approvePlan: (?P<v>"[^"]*")', f'"{approval_}"')

    def decide(self, section, key, value):
        """One value of site.yaml."""
        self.put(SITE, rf"(?m)^{section}:\n(?:(?:  .*)?\n)*?  {key}: (?P<v>.*)$", value)

    def host(self, node, switch, value):
        self.put(HOST_VARS.format(node), rf'(?m)^relay_agent_host_{switch}_state: "(?P<v>[a-z]+)"', value)

    def drill(self, value):
        """R0 may have the host take its outer table away (docs/runbooks/relay-agent-outer-filter.md, "The drill")."""
        self.put(HOST_VARS.format("ai-node3"), r"(?m)^relay_agent_host_outer_drill: (?P<v>true|false)$", value)

    def apply(self, node, value):
        self.put(site.VNETS, rf"(?m)^  {node}:\n(?:(?:    .*)?\n)*?    apply: (?P<v>true|false)$", value)

    def release(self, pinned):
        """relay_artifact, null or a made-up guest artifact (scripts/tests/relay_guest_release.py), and what CI renders for it."""
        artifact, probe = self.elsewhere / "release", (self.root / f"scripts/{PROBE_TOOL}.py").is_file()
        digest = made.write(artifact, made.make(**({"commit": self.relay()} if probe else {}))) if pinned else "null"
        self.put(guest_units.INPUTS, r"(?m)^  relay_artifact: (?P<v>\S+)$", digest)
        self.tool("relay_agent_guest_units", "render", *(("--artifact", artifact) if pinned else ()))
        if pinned:
            with_its_agent(artifact)
        self.tool("relay_agent_runtime", "guest", *(("--artifact", artifact) if pinned else ()))
        if pinned and probe:
            self.tool(PROBE_TOOL, "render", "--relay", self.elsewhere / "relay")

    def relay(self):
        """A relay repository with the probe in it. -> its commit."""
        clone, tool = self.elsewhere / "relay", importlib.import_module(PROBE_TOOL)
        if not clone.is_dir():
            (clone / tool.SOURCE).parent.mkdir(parents=True)
            shutil.copyfile(self.root / tool.COPY, clone / tool.SOURCE)
            command(clone, "git", "init", "--quiet")
            command(clone, "git", "add", "--all")
            command(clone, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                    "commit", "--quiet", "--message", "the probe")
        return command(clone, "git", "rev-parse", "HEAD")

    def tag(self):
        self.tags.append(f"relay-agent-host-{len(self.tags) + 1}")
        self.git("tag", self.tags[-1])

    # ---- what the automation proposes and the owner merges ----

    def propose(self, branch, wanted, notes=()):
        """Make the change of the automation's own pull request BRANCH, which it has to offer now."""
        if branch not in wanted:
            raise Stuck(f"the automation does not offer {branch}: {'; '.join(notes) or 'nothing waits'} "
                        f"(it offers {sorted(wanted) or 'nothing'})")
        review.edit(self.root, wanted[branch])

    def record(self, branch):
        self.propose(branch, review.records(self.root, self.key, self.facts))

    def rebuild(self, branch, image):
        """What the automation proposes for an image that is IMAGE now: a host release, or the template's protection."""
        self.image = image
        wanted, notes = review.image_wanted(self.root, self.report(), dict(enumerate(self.tags, 1)))
        offered = {}
        if "tag" in (wanted or {}):
            offered = review.records(self.root, self.key, self.facts, wanted["tag"])
        if "protection" in (wanted or {}):
            offered[review.PROTECTION_BRANCH] = review.protection_action(wanted["protection"])
        self.propose(branch, offered, notes)

    def report(self, waiting=(), clear=()):
        """What the change notice would say of the cluster that has applied this main (relay_agent_vm_job.py)."""
        found, rows = review.committed_state(self.root), []
        for name in waiting:
            state = found[name][0]
            rows.append({"name": name, "current": True, "plan": state["plan_id"], "spec_sha256": state["sha256"],
                         "text": f"the plan of {name}", "network_change": name == review.NETWORK_WORKSPACE,
                         "earliest_apply": "2026-01-02T11:00:00Z", "guard_ready_hosts": len(HOSTS), "refusal": None})
        release = host_facts.committed(self.root)["image_release_tag"] or None
        asked, days = yaml.safe_load(self.read(site.INPUTS))["image"], {}
        if self.image == "template":  # built from this main, and a run has said its days
            days = site.job.image_days({"image_url": asked["url"], "apt_snapshot": asked["apt_snapshot"]})
        return {"version": 1, "updated_at": "2026-01-02T12:00:00Z", "plans": rows, "guard_refusal": None,
                "approvals_to_clear": [f"{review.IAC}/{name}" for name in clear],
                "image": {"state": self.image, "release": None if self.image == "none" else release,
                          "ubuntu": days.get(site.job.IMAGE_UBUNTU), "packages": days.get(site.job.IMAGE_PACKAGES),
                          "applied_sequence": len(self.tags) or None}}

    def approve(self, name):
        report = self.report(waiting=[name])
        review.check_report(report, NOW)
        self.propose(f"relay-agent/approve-{name}", *review.decide(self.root, report, NOW))

    def clear(self, name):
        self.propose(f"relay-agent/clear-{name}", *review.decide(self.root, self.report(clear=[name]), NOW))


# ---- the state before the first merge --------------------------------------------------------------------------------

def conditions_open(estate):
    """ADR 0052's conditions, as they are before the pull request that records them (`sdn_on`). What main has recorded of them is said
    of its own cluster, and row 8 of a key that `begin` takes away."""
    before, head, rest = estate.read(CONDITIONS).partition("\n| # | Condition | Here |\n| --- | --- | --- |\n")
    table, end, after = rest.partition("\n\n")
    table, count = re.subn(r"(?m)^(\| (?:[1-9]|1[01]) \| [^|\n]+ \| ).+( \|)$", r"\1**Open**\2", table)
    if count != 11:
        raise Stuck(f"{CONDITIONS}: the table of the conditions has {count} rows, not 11")
    estate.write(CONDITIONS, before + head + table + end + after)


def begin(estate):
    """Nothing is switched on, whatever main has reached by now. The lock files that CI writes are there."""
    unset.applier(estate.root)
    unset.vm_site(estate.root)
    unset.agents_rules(estate.root)
    for name in (*APPLIER, *GUARDED, "relay-agent-release", "relay-agent-jobs"):
        estate.suspend(name, "true")
    for workflow in runtime.LOOKING.values():
        estate.looks(workflow, False)
    estate.proof("0" * 40, "")
    for section, key, value in (("state_encryption", "may_generate", "true"), ("bootstrap_login", "open_until", "closed"),
                                ("template", "protection", "true"),
                                ("test_vm", "enabled", "true"), ("runs", "probe", "r0-1"), ("runs", "gate", site.GATE_RUN_UNSET),
                                ("runs", "gate_image", site.GATE_IMAGE_UNSET)):
        estate.decide(section, key, value)
    for node in HOSTS:
        estate.apply(node, "false")
        for switch in SWITCHES:
            estate.host(node, switch, "off")
    estate.drill("false")
    estate.release(False)
    (estate.root / review.KEY_FILE).unlink(missing_ok=True)
    estate.write(host_facts.FILE, host_facts.text({**dict.fromkeys(host_facts.KEYS, ""), "corosync_link_networks": [],
                                                   "migration_networks": []}))
    conditions_open(estate)
    if not re.search(r"(?m)^  suspend: true$", estate.read(GATE_JOB)):
        estate.put(GATE_JOB, r"(?m)^spec:\n(?P<v>)", "  suspend: true\n")
    for name in MODULES:
        path = f"kubernetes/infra/relay-agent-{name}/.terraform.lock.hcl"
        if not (estate.root / path).is_file():
            estate.write(path, estate.read(LOCK))
    # A key and a CA certificate that nothing signs with: only their public halves are kept.
    with tempfile.TemporaryDirectory() as tmp:
        command(tmp, "openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", "k.pem")
        estate.key = command(tmp, "openssl", "ec", "-in", "k.pem", "-pubout") + "\n"
        certificate = command(tmp, "openssl", "req", "-x509", "-key", "k.pem", "-days", "3650", "-subj", "/CN=Test only",
                              "-addext", "basicConstraints=critical,CA:TRUE") + "\n"
    estate.reported = {"captured_at": "2026-01-02T03:04:05Z", "proxmox_ca_certificate": certificate,
                       "corosync_link_networks": ["192.0.2.0/24"], "migration_networks": ["192.0.2.0/24"]}


# ---- the path --------------------------------------------------------------------------------------------------------

def both(*changes):
    """Several changes in one pull request."""
    def change(estate):
        for one in changes:
            one(estate)
    return change


def unit_on(name):
    return lambda estate: estate.suspend(name, "false")


def approve(name):
    return lambda estate: estate.approve(f"relay-agent-{name}")


def clear(name):
    return lambda estate: estate.clear(f"relay-agent-{name}")


def proof_on(estate):
    estate.pin = estate.commit()
    for name in APPLIER:
        estate.suspend(name, "false")
    estate.proof(estate.pin, "")


def proof_approved(estate):
    estate.proof(estate.pin, f"plan-main-{estate.pin[:10]}")
    estate.put(PROOF.format("openbao-provision-job"), r"(?m)^ *MAY_GENERATE=(?P<v>yes|no)$", "no")


def proof_closed(estate):
    estate.proof(estate.pin, "")


def the_forges_key(estate):
    estate.propose(review.FORGE_KEY_BRANCH, review.forge_key(estate.root, forge_key.KEY))


def sdn_on(estate):
    """The pull request that unsuspends the first workspace with a credential records ADR 0052's conditions."""
    estate.put(CONDITIONS, r"(?m)^\| 8 \| .*(?P<v>\*\*Open\*\*)",
               f"Met on 2026-01-02 (invented): commit `{estate.commit()}`, key `{forge_key.FINGERPRINT[-16:]}`")
    estate.write(CONDITIONS, re.sub(r"(?m)^(\| (?:[1-9]|1[01]) \| .*)\*\*Open\*\*", r"\1Met on 2026-01-02 (invented)", estate.read(CONDITIONS)))
    estate.suspend("relay-agent-iac-sdn", "false")


def the_key(estate):
    estate.record(review.KEY_BRANCH)


def the_facts(estate):
    estate.facts = estate.reported
    estate.record(review.FACTS_BRANCH)


def may_generate_no_more(estate):
    estate.decide("state_encryption", "may_generate", "false")


def logins(until):
    """Until when the bootstrap script may log in to OpenBao (docs/runbooks/relay-agent-bootstrap.md, "The two logins")."""
    return lambda estate: estate.decide("bootstrap_login", "open_until", until)


def installer_of(estate, version, commit):
    """What `relay_agent_chart_contract.py generate --installer` writes in a checkout of that Relay release, whose installer applies the same
    objects as the one before."""
    document = json.loads(estate.read(runtime.CHART))
    document["installer"].update(relay_release=version, relay_commit_sha256=hashlib.sha256(commit.encode("ascii")).hexdigest())
    estate.write(runtime.CHART, runtime.pretty(document))


def relay_release(estate):
    estate.release(True)
    pin = yaml.safe_load(estate.read(guest_units.INPUTS))[guest_units.RELEASE_KEY]
    installer_of(estate, pin["version"], pin["commit"])


def host_switches(estate):
    """All but the build seed: the first release has no image, and a release without one is published only with the seed off."""
    for node in HOSTS:
        estate.host(node, "sdn_guard", "present")
    for switch in SWITCHES:
        if switch != "build_seed":
            estate.host("ai-node3", switch, "present")
    estate.apply("ai-node3", "true")


def build_seed_on(estate):
    estate.host("ai-node3", "build_seed", "present")


def release_without_image(estate):
    """The owner's first tag, for the hosts alone. What the release workflow asks of it (`named`) has to pass."""
    estate.tag()
    said = estate.tool("relay_agent_guest_units", "named", "--commit", estate.commit(), "--tag", estate.tags[-1])
    if "no image in this release" not in said:
        raise Stuck(f"{estate.tags[-1]}: the release workflow does not take it for one without an image: {said}")


def drill(value):
    return lambda estate: estate.drill(value)


def release_with_image(estate):
    estate.tag()
    estate.tool("relay_agent_guest_units", "named", "--commit", estate.commit(), "--tag", estate.tags[-1])


def image_release(estate):
    """The owner's release tag is signed and applied; the automation records it."""
    estate.rebuild(review.FACTS_BRANCH, "none")


def protection_off_after_a_failure(estate):
    estate.rebuild(review.PROTECTION_BRANCH, "failed")


def another_release(estate):
    estate.tag()
    estate.rebuild(review.FACTS_BRANCH, "failed")


def protection_on_again(estate):
    estate.rebuild(review.PROTECTION_BRANCH, "template")


def built(estate):
    """The image that the cluster built from the pinned release, as its report names it."""
    commit = yaml.safe_load(estate.read(guest_units.INPUTS))["relay_agent_vm_relay_release"]["commit"]
    return {"template_name": "relay-agent-vm-ba9876543210", "image_digest": "c" * 64, "relay_commit": commit}


def agents_image(estate):
    """What agents run from: the image that the cluster built from the hub's own release, with the VM agent of that release."""
    estate.propose(review.RUNS_BRANCH, *review.runs_wanted(estate.root, {**estate.report(), "built_image": built(estate)}))


def newer_agent(estate):
    """The pull request relay-agent/relay-release after a later release of the hub: its guest is the one of the VM image that stands, so its
    agent runs from that. What scripts/relay_agent_relay_release.py reads from the registry is made up here."""
    older, newer, commit = estate.elsewhere / "release", estate.elsewhere / "newer", "b2" * 20
    digest = made.write(newer, made.make(version=LATER, commit=commit))
    with_its_agent(newer)
    estate.write(guest_units.PAIR, guest_units.pair_text({
        "guest_release": made.VERSION, "guest_artifact": guest_units.pinned(estate.root), "agent_release": LATER, "agent_commit": commit,
        "agent_artifact": digest, "differs": "none"}))
    installer_of(estate, LATER, commit)
    estate.tool("relay_agent_runtime", "guest", "--artifact", older, "--agent", newer)
    release, why = runtime.next_release(estate.root, built(estate))
    if release is None:
        raise Stuck(f"the image that stands does not take the newer agent: {why}")
    review.run_from(estate.root, release)
    attempt = yaml.safe_load(estate.read(SITE))["agent_site"]["attempt"]
    if attempt != 2:
        raise Stuck(f"the site is approved with another runtime, so this release pairs it anew, and agent_site.attempt is {attempt}")


def hub_release(version):
    """The hub of that relay release, and what `generate` writes in a checkout of it: the comparison with its chart, which has known the
    owner's statement since the first of the two."""
    def change(estate):
        estate.put(runtime.pairing.HUB, r"chifor\.me/release: relay-(?P<v>[0-9.]+)-", version.removeprefix("v"))
        estate.write(runtime.CHART, runtime.pretty({**json.loads(estate.read(runtime.CHART)), "relay_release": version, "local_model": {
            "statement_sha256": hashlib.sha256(runtime.STATEMENT.encode()).hexdigest(), "since": made.VERSION}}))
    return change


def components(*names):
    """The hub's overlay as text, so that it stays the file a person wrote."""
    return lambda estate: estate.write(runtime.pairing.HUB_OVERLAY, estate.read(runtime.pairing.HUB_OVERLAY)
                                       + "".join(f"- ../../../components/{name}\n" for name in names))


def r2_on(estate):
    """The operator's one command, after the other one that names the approver."""
    approver_named(estate)
    key = estate.elsewhere / "policy-key.pem"
    key.write_bytes(made.owner()[1].encode("ascii"))
    estate.tool("relay_agent_runtime", "on", "--policy-key", key)


def last_merge_reverted(estate):
    """`git revert -m 1` of a merge: here a merge is one commit."""
    estate.git("revert", "--no-commit", "HEAD")


def approver_named(estate):
    """The operator's one command, with a program in the place of sops that gives what sops gives in form."""
    encrypted = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "relay-vm-site-approver", "namespace": "relay"},
                 "stringData": {runtime.pairing.SUBJECT_KEY: "ENC[AES256_GCM,data:eA==,iv:eA==,tag:eA==,type:str]"},
                 "sops": {"mac": "ENC[AES256_GCM,data:eA==,iv:eA==,tag:eA==,type:str]"}}
    runtime.pairing.name_approver(estate.root, "invented-subject", lambda *_, **__: subprocess.CompletedProcess(
        [], 0, yaml.safe_dump(encrypted, sort_keys=False), ""))


def policy_text(estate, epoch):
    """The policy of that epoch for the site that is approved, as it is signed."""
    sites = [{"tenantId": runtime.tenant(estate.root), "installationId": runtime.installation_of(row["publicKey"])}
             for row in runtime.approvals(estate.root)]
    return made.policy(epoch, installations=sites)


def the_hubs_program(command, **_):
    """In the place of the hub's image: what its program writes for the one site of this estate."""
    work = pathlib.Path(command[command.index("--volume") + 1].removesuffix(":/work"))
    entry = {**json.loads((work / "request.json").read_bytes()), "approvedBy": command[-2]}
    (work / "approvals.json").write_bytes(runtime.pretty({"version": 1, "approvals": [entry]}).encode("utf-8"))
    return subprocess.CompletedProcess(command, 0, '{"event":"proposed"}\n', "")


def site_approved(key, epoch):
    """The automation proposes the entry, and beside it what the site was, as relay-agent/site-approval. A person starts from that and adds the
    policy to be signed, which names what follows from the key. The owner merges the two as one."""
    def change(estate):
        request = {**runtime.entry_of(runtime.documents(estate.root)[2]), "publicKey": key * 43}
        try:
            _, late = runtime.pairing.propose_into(estate.root, request, runtime.pairing.approver(estate.root), the_hubs_program)
        except runtime.pairing.Problem as error:
            raise Stuck(f"the automation does not propose the site: {error}") from None
        if len(late) != (epoch > 1):
            raise Stuck(f"before policy {epoch} is there the proposal says that this is missing: {late}")
        estate.write(runtime.REQUEST, runtime.pretty(json.loads(policy_text(estate, epoch))["policy"]))
        wrong = runtime.request_of_another_site(estate.root)
        if wrong:
            raise Stuck("; ".join(wrong))
    return change


def policy_signed(epoch):
    return lambda estate: estate.write(f"{runtime.POLICY}/policy.json", policy_text(estate, epoch))


def run_two(on):
    return lambda estate: estate.write(runtime.AGENT_OVERLAY, runtime.recovery(estate.read(runtime.AGENT_OVERLAY), on))


def vm_sites_off(estate):
    estate.tool("relay_agent_runtime", "off")


def test_vm_off(estate):
    estate.decide("test_vm", "enabled", "false")


def clear_all(estate):
    """The approvals of one run, emptied together once it is over. The automation offers one pull request for each."""
    for name in approval.WORKSPACES:
        approval.set_approval(name, False, estate.root / review.IAC, False)


def r1_run(estate):
    estate.decide("runs", "gate", "r1-1")
    estate.decide("runs", "gate_image", "registry.chifor.me/relay/vm-provider-cli@sha256:" + "ef" * 32)
    estate.put(GATE_JOB, r"(?m)^(?P<v>  suspend: true\n)", "")


def protection(value):
    return lambda estate: estate.decide("template", "protection", value)


def teardown_path(unit):
    return lambda estate: estate.put(FLUX.format(f"relay-agent-iac-{unit}"), r"(?m)^  path: (?P<v>\S+)$",
                                     f"./{review.IAC}/teardown/{unit}")


def teardown_stage_two(estate):
    head, mark, stage = estate.read(TEARDOWN_VM).partition("  # ---- stage 2")
    title, newline, body = stage.partition("\n")
    estate.write(TEARDOWN_VM, head + mark + title + newline + re.sub(r"(?m)^  # ", "  ", body))


def hosts_absent(estate):
    for node in HOSTS:
        for switch in SWITCHES:
            if not re.search(rf'(?m)^relay_agent_host_{switch}_state: "off"', estate.read(HOST_VARS.format(node))):
                estate.host(node, switch, "absent")
    estate.apply("ai-node3", "false")


def provision_absent(estate):
    estate.put(PROVISION, r'(?m)^  RELAY_AGENT_IAC_PROVISION_MODE: "(?P<v>present)"$', "absent")
    estate.put(PROVISION, r'(?m)^  RELAY_AGENT_IAC_ABSENT_CONFIRM: "(?P<v>)"$', "workspaces-destroyed")


def namespaces_go(estate):
    for rel, times in ((NAMESPACES, 2), ("kubernetes/apps/relay-agent-release/namespace.yaml", 1),
                       *((rel, 1) for rel in site.TERRAFORM_FILES.values())):
        estate.put(rel, r"(?m)^    kustomize\.toolkit\.fluxcd\.io/prune: (?P<v>disabled)$", "enabled", times)
    # And the rules that guard them, or they stay in the cluster after their file is gone.
    pattern = r"(?m)^  annotations: \{ kustomize\.toolkit\.fluxcd\.io/prune: (?P<v>disabled) \}$"
    for rel in (APPROVAL_RULE, *(f"kubernetes/apps/{name}/{path.name}" for name in GUARDED
                                 for path in sorted((estate.root / "kubernetes/apps" / name).glob("*.yaml")))):
        times = len(re.findall(pattern, estate.read(rel)))
        if times:
            estate.put(rel, pattern, "enabled", times)


# (title, the change). The commit relay-agent/site-values follows by itself wherever a merge moved the pin.
# The build and R0 are one run, so the approvals of the network, the template and the pool stand together until it is over.
# R1 comes after the test VM has gone: the gate refuses to work beside a VM that is neither its own nor the template.
# A build that failed comes after the run here; it can come at any time, once the approval of the template is cleared.
PATH = (
    ("the applier and its no-op proof are switched on", proof_on),
    ("approve the no-op proof", proof_approved),
    ("the forge's key", the_forges_key),
    ("the units and the switches of the hosts", both(
        *(unit_on(name) for name in ("relay-agent-source", *GUARDED, "relay-agent-iac", "relay-agent-release")),
        host_switches, drill("true"))),
    ("the release key, and no passphrase any more", both(release_without_image, the_key, proof_closed, may_generate_no_more)),
    ("the logins of the bootstrap are open", logins('"2026-01-02T20:00:00Z"')),
    ("the logins of the bootstrap are closed", logins("closed")),
    ("the relay release, the facts and the workspace units", both(
        the_facts, relay_release, build_seed_on, unit_on("relay-agent-jobs"), sdn_on, unit_on("relay-agent-iac-vm"))),
    ("approve the SDN plan", both(release_with_image, approve("sdn"))),
    ("the host release the image is built from", image_release),
    ("approve the template plan", approve("template")),
    ("approve the pool plan", approve("pool")),
    ("the three approvals are cleared, and the test VM goes", both(clear_all, test_vm_off)),
    ("approve the pool plan: its removal", approve("pool")),
    ("clear the approval of the removal", clear("pool")),
    ("the drill is over, and the run of the gate", both(drill("false"), r1_run)),
    ("the build failed: the template's protection off", protection_off_after_a_failure),
    ("approve that", approve("template")),
    ("clear that", clear("template")),
    ("another host release for the image", another_release),
    ("approve the new build VM", approve("template")),
    ("clear its approval", clear("template")),
    ("the template exists: its protection on", protection_on_again),
    ("approve the protection", approve("template")),
    ("clear the approval of the protection", clear("template")),
    ("R2: the hub's release", hub_release(made.VERSION)),
    ("agents run from the built image", agents_image),
    ("R2: on", r2_on),
    ("R2: on, taken back by one revert", last_merge_reverted),
    ("R2: on again", last_merge_reverted),
    ("R2: approve the site and its policy", site_approved("k", 1)),
    ("R2: the signed policy, and run 2", both(policy_signed(1), components("relay-fleet-policy"), run_two(True))),
    ("R2: run 2 is over", run_two(False)),
    ("R2: a later release of the hub", hub_release(LATER)),
    ("R2: its agent runs from the VM image that stands", newer_agent),
    ("R2: the site is to be paired anew", lambda estate: estate.decide("agent_site", "attempt", "3")),
    ("R2: approve its new key and the policy for it", site_approved("n", 2)),
    ("R2: the policy for its new key, signed", policy_signed(2)),
    ("R2: everything of the VM site off", vm_sites_off),
    ("teardown: the pool's destroy stage", teardown_path("vm")),
    ("teardown: approve the pool's destroy", approve("pool")),
    ("teardown: clear it", clear("pool")),
    ("teardown: the template's protection off", protection("false")),
    ("teardown: approve that", approve("template")),
    ("teardown: clear that", clear("template")),
    ("teardown: the template's destroy stage", teardown_stage_two),
    ("teardown: approve the template's destroy", approve("template")),
    ("teardown: clear the template's destroy", clear("template")),
    ("teardown: the SDN's destroy stage", teardown_path("sdn")),
    ("teardown: approve the SDN's destroy", approve("sdn")),
    ("teardown: clear the SDN's destroy", clear("sdn")),
    ("teardown: the hosts' roles absent", hosts_absent),
    ("teardown: the OpenBao side absent", provision_absent),
    ("teardown: the namespaces may go", namespaces_go),
)
# Not made here: the last pull request of the teardown, which removes the files themselves, and their tests with them.


def walk(estate):
    """Make the path in ESTATE; after every commit yield (title, commit)."""
    begin(estate)
    estate.git("commit", "--quiet", "--allow-empty", "--message", "the history begins")
    estate.git("update-ref", "refs/remotes/origin/main", "main")
    estate.merge("nothing is switched on")
    yield "nothing is switched on", estate.commit()
    for title, change in (("", None), *PATH):
        if change is not None:
            try:
                change(estate)
                moved = estate.merge(title)
            except (Stuck, review.Problem, approval.Problem, site.Problem) as error:
                raise Stuck(f"{title}: {error}") from None
            if not moved:
                raise Stuck(f"{title}: it changes nothing")
            yield title, estate.commit()
        # What .gitea/workflows/relay-agent-site-render.yaml opens after a merge that moved the pin.
        if estate.merge("relay-agent/site-values"):
            yield "relay-agent/site-values", estate.commit()


# ---- the tests after a step ------------------------------------------------------------------------------------------

ENVIRONMENT = {"KUBECONFIG": "/nonexistent/relay-agent-path/kubeconfig", "PYTHONDONTWRITEBYTECODE": "1",
               **dict.fromkeys(("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"),
                               "http://127.0.0.1:9"), **dict.fromkeys(("NO_PROXY", "no_proxy"), "localhost,127.0.0.1,::1")}
CREDENTIALS = re.compile(r"(BAO|VAULT|PROXMOX_VE|PVE|TF_VAR)_.*|TF_ENCRYPTION|(GITEA|FORGE)_TOKEN")
TIMEOUT = 1200  # of one test: the longest takes over 7 minutes beside three others, and a busy runner is slower


# The options that the call may have: none of them changes what the script does. `cwd` is the repository's root, and the output is kept.
OPTIONS = {"cwd", "capture_output", "text", "timeout", "check", "encoding", "errors"}


def started_by(test, constants):
    """The path of the script that TEST starts, or None. Behind its docstring it begins with `done = subprocess.run([bash, script], ...)`,
    and the next statement is `self.assertEqual(done.returncode, 0, ...)`. There the script is a string, a constant of the module, or
    str() of one, and the constant is a string or Path(__file__).with_name("...")."""
    def value(node):
        return ast.unparse(constants.get(node.id, node) if isinstance(node, ast.Name) else node)

    if ast.unparse(test.args) != "self" or any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in ast.walk(test)):
        return None
    match test.body[1 if ast.get_docstring(test) else 0:]:
        case [ast.Assign(targets=[ast.Name(id=done)], value=ast.Call(args=[ast.List(elts=[bash, script])], keywords=options) as call),
              ast.Expr(value=ast.Call(args=[asked, ast.Constant(value=0), *_]) as check), *_]:
            given = {option.arg: value(option.value) for option in options}
        case _:
            return None
    if (ast.unparse(call.func) != "subprocess.run" or value(bash) not in ("'bash'", "shutil.which('bash')")
            or ast.unparse(check.func) != "self.assertEqual" or ast.unparse(asked) != f"{done}.returncode"
            or not given.keys() <= OPTIONS or given.get("capture_output") != "True"
            or given.get("cwd", "Path(__file__).resolve().parents[2]").removeprefix("pathlib.") != "Path(__file__).resolve().parents[2]"):
        return None
    match script:
        case ast.Constant(value=str(path)):
            return path
        case ast.Name(id=name) | ast.Call(func=ast.Name(id="str"), args=[ast.Name(id=name)], keywords=[]):
            match constants.get(name):
                case ast.Constant(value=str(path)):
                    return path
                case ast.Call(func=func, args=[ast.Constant(value=str(beside))]) if ast.unparse(func) == "Path(__file__).with_name":
                    return f"scripts/tests/{beside}"
    return None


def scripts_of(root):
    """{module: {a test-relay-agent-*.sh: the (class, test) that starts it}}. A test that says ok has to have seen the script end with 0,
    and that is read from the syntax tree: the form of `started_by`, in a class that has nothing in it but tests, with no decorator
    but a skip, and with names that the module gives once. Any other script is not in here, and the path starts it by itself. That only
    settles who starts a script. Whether it ran is never taken from here (`left_out`)."""
    out, scripts = {}, {f"scripts/tests/{path.name}": path.name for path in (root / "scripts/tests").glob("test-relay-agent-*.sh")}
    for path in sorted((root / "scripts/tests").glob("test_relay_agent_*.py")):
        text = path.read_text(encoding="utf-8")
        if "test-relay-agent-" not in text:
            continue
        module = ast.parse(text)
        given = [node.name if isinstance(node, (ast.ClassDef, ast.FunctionDef)) else ast.unparse(node) for node in ast.walk(module)
                 if isinstance(node, (ast.ClassDef, ast.FunctionDef)) or isinstance(getattr(node, "ctx", None), ast.Store)]
        constants = {node.targets[0].id: node.value for node in module.body if isinstance(node, ast.Assign)
                     and isinstance(node.targets[0], ast.Name) and given.count(node.targets[0].id) == 1}
        for case in module.body if "subprocess.run" not in given else ():
            if not isinstance(case, ast.ClassDef) or given.count(case.name) > 1 or [*map(ast.unparse, case.bases)] != ["unittest.TestCase"]:
                continue
            tests = case.body[1 if ast.get_docstring(case) else 0:]
            if not all(isinstance(test, ast.FunctionDef) and test.name.startswith("test") for test in tests):
                continue
            for test in tests:
                script = scripts.get(started_by(test, constants))
                if script and given.count(test.name) == 1 and all(ast.unparse(one).startswith("unittest.skip")
                                                                  for one in (*case.decorator_list, *test.decorator_list)):
                    out.setdefault(path.stem, {})[script] = (case.name, test.name)
    return out


def left_out(scripts, output, ended):
    """A line for each of the SCRIPTS of a module (`scripts_of`) without a good run. The test that starts it has to say ok in the OUTPUT
    of the module: it may be skipped. And bash has to have ENDED it, with 0 each time (`Clone.ended`): the test may start another file."""
    lines = []
    for script, (case, test) in scripts.items():
        # A test with a docstring says its name, and the docstring on the next line. Any other one says the result behind its name.
        ok = re.search(rf"(?m)^{test} \([\w.]*\b{case}\b[\w.]*\)(?:\n.*)? \.\.\. ok$", output)
        why = ([] if ok else [f"{case}.{test} does not say ok"]) + ([] if ended.get(script) == {"0"} else [
            f"bash ended it with {', '.join(sorted(ended[script]))}" if script in ended else "no bash ended it"])
        if why:
            lines.append(f"no good run of {script}, and the path starts it nowhere else: {', and '.join(why)}")
    return lines


TESTS = ("scripts/tests/test_relay_agent_*.py", "scripts/tests/test-relay-agent-*.sh")


def suite(root):
    """{name: command} of what has to be green: as scripts/relay-agent-offline-check.sh finds it, and NEIGHBOURS. But a shell test that a
    module starts (`scripts_of`) is not started a second time, and that module says which tests it ran (-v)."""
    out, started = {}, scripts_of(root)
    for path in sorted((root / "scripts").glob("relay_agent_*.py")):
        if re.search(r"""["']check["']""", path.read_text(encoding="utf-8")):
            out[f"{path.stem} check"] = (sys.executable, f"scripts/{path.name}", "check")
    tests = root / "scripts/tests"
    for name in (*sorted(path.stem for path in tests.glob("test_relay_agent_*.py")), *NEIGHBOURS):
        # As script-tests runs them, one module at a time.
        out[name] = (sys.executable, "-m", "unittest", "discover", "-s", "scripts/tests", "-p", f"{name}.py",
                     *(f"-k={part}" for part in NEIGHBOURS.get(name, ())), *(("-v",) if name in started else ()))
    for path in sorted(tests.glob("test-relay-agent-*.sh")):
        if not any(path.name in scripts for scripts in started.values()):
            out[path.name] = ("bash", f"scripts/tests/{path.name}")
    return out


# What the long tests take along the whole path on a runner, four at once, all runs of a test together, in seconds. Only the
# sharing hangs on it: a wrong number makes one part longer, and no test is lost. Each log ends with the numbers of its part. These
# are the medians of five whole green runs of 1 January 2027, in five parts. A part takes a quarter of its sum and about two minutes.
SECONDS = {
    "test_relay_agent_vm_job": 5844,
    "test_relay_agent_owner_bootstrap": 4419,
    "test_relay_agent_plan_review": 3812,
    "test_relay_agent_site": 3520,
    "test_relay_agent_host_run": 2892,
    "test_relay_agent_guest_units": 2496,
    "test_relay_agent_host_pull": 2015,
    "test_relay_agent_sdn_guard": 1333,
    "test_relay_agent_iac_manifests": 884,
    "test_relay_agent_pairing": 715,
    "test_relay_agent_guards": 550,
    "test_relay_agent_iac_provision": 530,
    "test_relay_agent_ci_workflows": 363,
    "test_relay_agent_vm_image": 294,
    "test_relay_agent_network_change_alert": 247,
    "test_relay_agent_outer_filter": 202,
    "test_tofu_controller": 126,
    "test_relay_agent_vm_build_vm": 125,
}
OTHER = 20  # a test that is not named above: a short one, or a new one. The 34 short ones take 19 seconds each on average


def share(names, seconds, part, parts):
    """The names of one part. The longest test goes first, and each to the part that has the least to do so far."""
    mine, loads = set(), [0] * parts
    for name in sorted(names, key=lambda name: (-seconds.get(name, OTHER), name)):
        least = loads.index(min(loads))
        loads[least] += seconds.get(name, OTHER)
        if least == part - 1:
            mine.add(name)
    return mine


# Tests of other parts of this repository that read a file the path changes: script-tests runs them too. With names, only
# these classes of the module: the ones that judge the tree, and not the module's own rules on edited copies.
NEIGHBOURS = {
    "test_manifest_paths": ("StagedRelayTrees", "DiscoverPathsAgainstRealRepo"),
    "test_tofu_controller": ("FluxUnits", "Applied", "Controller", "Network", "Proof", "StateEncryption"),
}


# ---- what a change asks for ------------------------------------------------------------------------------------------

WORKFLOW = ".gitea/workflows/relay-agent-path-of-merges.yaml"
# What this work shares with the rest of the repository, each as the path filter of WORKFLOW names it.
COMMON = ("ansible/host_vars/ai-node*.yml", "ansible/roles/pr_reviewer/defaults/main.yml", "ansible/site.yml", "inventory/hosts.yml",
          "justfile", runtime.pairing.HUB, "kubernetes/edge/hostnames.yaml")
# This work's name. Not the hub's settings and volumes for the repositories, archives, messages and orders of all its agents.
OURS = re.compile(r"relay[-_]agent(?![-_](?:git|archives?|communication|control[-_]plane)(?![a-z]))", re.IGNORECASE)
# A string or a command that ends on its line. An apostrophe in a word does not begin one. Three quotes or backticks in a row, as the
# justfile has them, end only at three more. An escaped quote ends no string in double quotes, neither one nor three.
CLOSED = re.compile(r"""('{3}|`{3}).*?\1|"{3}(?:\\.|[^\\])*?"{3}|(?<!\w)(?!"{3}|'{3})(?:"(?:\\.|[^"\\])*"|'[^']*')|`[^`]+`""")


def goes_on(line):
    """Whether LINE leaves a bracket, a quote or a backtick open, begins a block string (| or >), or ends in a backslash. The backslash
    counts only where the line is not indented: an indented one is a line of a recipe, and so is the next one then. In doubt the
    line goes on: an apostrophe in a word counts as an open quote, and so does a string with a " #" in it."""
    text = CLOSED.sub("", re.split(r"\s#", line)[0]).rstrip()
    if text.endswith("\\") and not line[:1].isspace():
        return True
    return bool(re.search(r"""["'`]|[|>][-+\d]*$""", text)) or sum(map(text.count, "[{(")) != sum(map(text.count, "]})"))


def named_line(diff):
    """The first line in DIFF, which holds one whole file, that counts. None when there is none. Three kinds count:
      - one that changed and has our name in it or in a line that it stands under: a key, an entry of a list, a recipe;
      - one that changed and has a line with our name under it, in the old file or in the new one;
      - one that did not change, and by the change of another one came under the name or out of it, unless it is a comment or empty.
    A changed line BESIDE one with the name does not count, and that is meant: the `tags` of a play whose `roles` name one of ours. The
    path changes only the lines of this work, so that change is the same after every merge, and the tests after the last one judge it.
    What a line stands under is told by how far in it stands. In a value that goes on over several lines that need not be so: with
    such a one under our name the file counts as one that cannot be read."""
    _, shown, lines = diff.partition("\n@@")
    if not shown:
        raise ValueError("git shows no changed line of a changed file")
    lines, found = lines.split("\n")[1:], []
    # In the old file and in the new one, what the next line can stand under: (how far in, whether the name is in it or above it, where).
    above = {"-": [], "+": []}
    for number, line in enumerate(lines):
        sign, text = line[:1], line[1:].strip()
        if sign not in ("=", "-", "+", "\\"):
            raise ValueError("git shows a line without a sign")
        key = text and not text.startswith("#")  # a comment and an empty line belong to what stands before them
        depth = 2 * (len(line) - len(line[1:].lstrip())) + text.startswith("-")  # a list may stand as far in as its key
        named = []
        for keys in (above[side] for side in "-+" if sign in ("=", side)):
            if key:
                while keys and keys[-1][0] >= depth:
                    keys.pop()
                keys.append((depth, bool(OURS.search(text) or keys and keys[-1][1]), number))
            named.append(bool(OURS.search(text) or keys and keys[-1][1]))
            if OURS.search(text):  # a comment with the name too, but only under what stands less far in: it often opens the next part
                found += [at for far, _, at in keys if far < depth and lines[at][0] != "="]
        if any(named) and (sign != "=" or key and not all(named)):
            found.append(number)
        if key and any(named) and goes_on(line[1:]):
            raise ValueError("a line with relay_agent in it or above it goes on in the next one")
    return lines[min(found)] if found else None


def short_way(root):
    """-> (whether the tests after the last merge are enough for the commit that is checked out in ROOT, why)."""
    try:
        if command(root, "git", "status", "--porcelain", "--untracked-files=normal"):
            return False, "there is a change that no commit holds"
        base = command(root, "git", "merge-base", "refs/remotes/origin/main", "HEAD")
        changed = [rel for rel in command(root, "git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD").split("\0") if rel]
        if not changed:
            return False, "nothing is changed against main: this is a commit of main"
        # The filter of main, not that of the change. `*` matches a `/` here, so it finds more than the forge does, never less. That
        # does not hold for an entry with one of the forge's other signs: `**/` is no directory there too, and `!` takes files out.
        filters = yaml.safe_load(command(root, "git", "show", f"{base}:{WORKFLOW}"))[True]["pull_request"]["paths"]
        others = [path for path in filters if re.search(r"^!|\*\*/|[?+\[\]\\]", path)]
        if others:
            raise ValueError(f"the filter has {others[0]}, which the forge may read in another way")
        own = [rel for rel in changed if any(fnmatch.fnmatchcase(rel, path) for path in filters if path not in COMMON)]
        if own:
            return False, f"{own[0]} is a file of this work" + (f", and {len(own) - 1} more are" if own[1:] else "")
        common = [rel for rel in changed if any(fnmatch.fnmatchcase(rel, path) for path in COMMON)]
        if not common:
            return False, "no changed file is one that starts this check"
        # For the forge a `*` ends at a `/`. So ansible/host_vars/ai-node3/a.yml is none of the shared files, and yet it is for a host that
        # has one. There is no such file today, and what it would be is not decided here.
        nested = [rel for rel in common if not any(fnmatch.fnmatchcase(rel, path) and rel.count("/") == path.count("/") for path in COMMON)]
        if nested:
            return False, f"{nested[0]} is in a folder below the shared files, and the forge's filter does not find it"
        attributes = [rel for rel in changed if rel.split("/")[-1] == ".gitattributes"]
        if attributes:
            return False, f"{attributes[0]} says how git shows a file and checks it out"
        for rel in common:
            line = named_line(command(root, "git", "diff", "--text", "--unified=1000000", "--output-indicator-context==", "--no-renames",
                                      "--no-color", "--no-ext-diff", "--no-textconv", base, "HEAD", "--", rel))
            if line:
                return False, f"{rel} is changed at a line with relay_agent in it, above it or under it: {line[:120]}"
        return True, f"only {', '.join(common)} changed, at no line with relay_agent in it, above it or under it"
    except Exception as error:  # noqa: BLE001 - whatever it was, nobody knows what changed
        return False, f"what changed cannot be read: {type(error).__name__}: {' '.join(str(error).split())[:300]}"


# What a module that starts shell tests finds first in PATH as `bash`. It is the real one, and where a test-relay-agent-*.sh is all that it
# gets, it writes down how that ended. So a run is proved by its end, and not only by what the module says of it.
BASH = """#!/bin/sh
case "$#:$1" in
  1:*test-relay-agent-*.sh) ;;
  *) exec {bash} "$@" ;;
esac
{bash} "$1"
status=$?
printf '%s\\t%s\\t%s\\n' "$status" "$(pwd -P)" "$1" >>{ends}
exit "$status"
"""


class Clone:
    """A clone of the estate in which one test runs at a time, what that test read, and how its shell tests ended."""

    def __init__(self, estate, directory):
        self.root, self.temporary, self.shell, self.ends = (directory / name for name in ("clone", "tmp", "shell", "ends"))
        self.temporary.mkdir(parents=True)
        self.shell.mkdir()
        text = BASH.format(bash=shlex.quote(shutil.which("bash") or "/bin/bash"), ends=shlex.quote(str(self.ends)))
        (self.shell / "bash").write_text(text, encoding="utf-8", newline="\n")
        (self.shell / "bash").chmod(0o755)
        command(directory, "git", "clone", "--quiet", "--shared", str(estate.root), str(self.root))
        self.commit, self.rows = None, {}

    def at(self, commit):
        """Bring the clone to COMMIT, with nothing left in it of the test before."""
        if commit != self.commit:
            command(self.root, "git", "fetch", "--quiet", "--tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
            command(self.root, "git", "update-ref", "refs/remotes/origin/main", commit)
            self.commit = commit
        command(self.root, "git", "checkout", "--quiet", "--force", "-B", "main", commit)
        command(self.root, "git", "clean", "--quiet", "-ffdx")
        command(self.root, "git", "pack-refs", "--all")
        self.rows = dict(reversed(row.split("\t")) for row in
                         command(self.root, "git", "ls-tree", "-r", "--format=%(objectname)%x09%(path)", commit).split("\n"))

    def ended(self):
        """{a test-relay-agent-*.sh of this clone: the exit statuses it ended with} in the last run, when that was one with a PROOF."""
        out = {}
        for status, place, path in (row.split("\t") for row in self.ends.read_text(encoding="utf-8").splitlines()):
            path = pathlib.Path(place, path).resolve()
            if path.parent == (self.root / "scripts/tests").resolve():
                out.setdefault(path.name, set()).add(status)
        return out

    def run(self, arguments, proof=False):
        """-> (exit status, output, what it saw: (the paths of the tree, {file it read: blob}, the directories it listed or
        None when it read the index), or None when it asked the history). With a PROOF, `ended` knows how its shell tests ended."""
        files = [rel for rel in self.rows if not (self.root / rel).is_symlink()]
        refs = [path for path in (self.root / ".git/refs", self.root / ".git/packed-refs") if path.exists()]
        refs = [path for ref in refs for path in ([ref] if ref.is_file() else (p for p in ref.rglob("*") if p.is_file()))]
        places = sorted({str(parent) for rel in self.rows for parent in pathlib.PurePosixPath(rel).parents})
        index = self.root / ".git/index"
        for path in (*(self.root / rel for rel in files), *refs, *(self.root / rel for rel in places), index):
            os.utime(path, ns=(0, path.stat().st_mtime_ns))
        env = {key: value for key, value in os.environ.items() if not CREDENTIALS.fullmatch(key)}
        env.update(ENVIRONMENT, TMPDIR=str(self.temporary))
        self.ends.write_text("", encoding="utf-8")
        if proof:
            env["PATH"] = f"{self.shell}{os.pathsep}{env.get('PATH', os.defpath)}"
        # As in script-tests.yaml, the test and all that it starts are one process group, and what is left of it when the test has ended is
        # killed. Until wait() no other group can have its number. Here `timeout` kills the whole group at the limit. ALRM is what its own
        # clock sends, so it does the same when this program is taken away with a cancelled run. There TERM would not be enough: it can be
        # ignored, and nobody is left to kill later. The system sends it when the THREAD ends that started the child: a place of the pool,
        # and that one waits here. The output goes to a file: a program in a session of its own could hold a pipe open.
        begun = time.monotonic()
        with tempfile.TemporaryFile() as said:
            leader = subprocess.Popen(["setpriv", "--pdeathsig", "ALRM", "timeout", "--signal=KILL", str(TIMEOUT), *arguments],
                                      cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=said, stderr=subprocess.STDOUT,
                                      process_group=0)
            os.waitid(os.P_PID, leader.pid, os.WEXITED | os.WNOWAIT)
            os.killpg(leader.pid, signal.SIGKILL)
            status = leader.wait()
            said.seek(0)
            output = said.read().decode("utf-8", "replace")
        if status != 0 and time.monotonic() - begun >= TIMEOUT:
            status, output = 124, f"{output}\nno end after {TIMEOUT} seconds"

        def used(path):
            try:
                return path.stat().st_atime_ns != 0
            except FileNotFoundError:
                return True

        if any(used(path) for path in refs):
            return status, output, None
        read = {rel: self.rows[rel] for rel in files if used(self.root / rel)}
        listed = None if used(index) else {rel for rel in places if used(self.root / rel)}
        return status, output, (frozenset(self.rows), read, listed)


def keeps_access_times(directory):
    probe = directory / "probe"
    probe.write_text("x", encoding="ascii")
    os.utime(probe, ns=(0, probe.stat().st_mtime_ns))
    untouched = probe.stat().st_atime_ns == 0
    probe.read_text(encoding="ascii")
    return untouched and probe.stat().st_atime_ns != 0


class Tests:
    """Run what has to be green, on as many clones at once as there are jobs."""

    def __init__(self, estate, directory, jobs, wanted):
        self.estate, self.wanted = estate, wanted
        self.clones = queue.SimpleQueue()
        for number in range(jobs):
            self.clones.put(Clone(estate, directory / f"clone-{number}"))
        self.pool = concurrent.futures.ThreadPoolExecutor(jobs)
        self.scripts = scripts_of(estate.root)
        self.green = {}  # name -> [what it saw (`Clone.run`)]
        self.names = {}  # (blob, name) -> whether the file has that name in it
        self.remember = keeps_access_times(directory)
        if not self.remember:
            print("path-of-merges: this file system keeps no access times: every test runs after every step", flush=True)

    def _one(self, name, arguments, commit):
        clone = self.clones.get()
        try:
            clone.at(commit)
            begun = time.monotonic()
            status, output, saw = clone.run(arguments, proof=name in self.scripts)
            return name, status, output, saw, clone.ended(), time.monotonic() - begun
        finally:
            self.clones.put(clone)

    def _says(self, blob, name):
        if (blob, name) not in self.names:
            content = subprocess.run(["git", "-C", str(self.estate.root), "cat-file", "blob", blob], capture_output=True, check=True).stdout
            self.names[blob, name] = name.encode() in content
        return self.names[blob, name]

    def _the_same(self, saw, rows):
        """Whether a test that saw that would see the same in the tree ROWS."""
        there, read, listed = saw
        if any(rows.get(rel) != blob for rel, blob in read.items()):
            return False
        for rel in there ^ rows.keys():
            if listed is None:
                return False
            place = pathlib.PurePosixPath(rel).parent
            # The entry of a directory that itself came or went with the file is in the directory above it.
            while not any(path.startswith(f"{place}/") for path in there) or not any(path.startswith(f"{place}/") for path in rows):
                if str(place) == ".":
                    break
                if str(place) in listed:
                    return False
                place = place.parent
            if str(place) in listed or any(self._says(blob, pathlib.PurePosixPath(rel).name) for blob in read.values()):
                return False
        return True

    def _unless_seen(self, name, commit, rows):
        """-> (name, status, output, seconds), or None when it was green on the same files."""
        if self.remember and any(self._the_same(saw, rows) for saw in tuple(self.green.get(name, ()))):
            return None
        name, status, output, saw, ended, seconds = self._one(name, self.wanted[name], commit)
        for line in left_out(self.scripts.get(name, {}), output, ended) if status == 0 else ():
            status, output = 1, f"{output}\n{line}"
        if status == 0 and saw is not None:
            self.green.setdefault(name, []).append(saw)
        return name, status, output, seconds

    def _groups(self, name, rows):
        """The steps behind the first one, as lists of their numbers. To a test that reads the files which the first run read, the steps of
        one list are the same. So when the first of them has run it nearly always saves the others. That is only a guess about the
        order: `_unless_seen` decides by what a run really saw. Without a good first run every step stands alone."""
        if not self.remember or name not in self.green:
            return [[number] for number in range(1, len(rows))]
        _, read, listed = self.green[name][0]
        groups = []  # [(what such a test would see after the first step of the list, the list)]
        for number in range(1, len(rows)):
            for would_see, steps in groups:
                if self._the_same(would_see, rows[number]):
                    steps.append(number)
                    break
            else:
                here = {rel: rows[number][rel] for rel in read if rel in rows[number]}
                groups.append(((frozenset(rows[number]), here, listed), [number]))
        return [steps for _, steps in groups]

    def along(self, commits):
        """Start every test on the first of COMMITS, and each on the others as soon as it is known what it reads, one of each group first.
        -> [{name: the future of `_unless_seen`} of each commit]. Stuck when one of them changes a test."""
        rows = [dict(reversed(row.split("\t")) for row in
                     self.estate.git("ls-tree", "-r", "--format=%(objectname)%x09%(path)", commit).split("\n")) for commit in commits]
        changed = sorted({rel for tree in rows for rel, _ in tree.items() ^ rows[-1].items()
                          if any(fnmatch.fnmatchcase(rel, one) for one in TESTS)})
        if changed:
            raise Stuck(f"a step of the path changes {', '.join(changed)}. Which tests there are, and which of them start a shell test, "
                        "is read only once, on the last commit")
        found = [{name: concurrent.futures.Future() for name in self.wanted} for _ in commits]

        def hand_out(name, groups):
            """Each of these GROUPS of steps to the pool. When it refuses one, for want of a thread, the steps of this one and of all
            behind it get the error: nobody else would end the wait for them."""
            for position, (number, *others) in enumerate(groups):
                try:
                    self.pool.submit(one, name, number, others)
                except Exception as error:  # noqa: BLE001 - whoever waits for these futures gets it
                    for left in (step for group in groups[position:] for step in group):
                        # The pool puts a group into its queue before it asks for the thread. So another place may run this one all the
                        # same, and who comes second finds the future done.
                        with contextlib.suppress(concurrent.futures.InvalidStateError):
                            found[left][name].set_exception(error)
                    return

        def one(name, number, others=()):
            """The test after step NUMBER, and then the OTHERS of its group, whatever its end was. A red run saves none of them: each runs
            by itself, so the log shows whether a fault is there after every step or came once. Nothing in the pool waits for another."""
            try:
                found[number][name].set_result(self._unless_seen(name, commits[number], rows[number]))
            except Exception as error:  # noqa: BLE001 - whoever waits for this future gets it
                found[number][name].set_exception(error)
            hand_out(name, [[other] for other in others])

        def first(name):
            one(name, 0)
            try:
                groups = self._groups(name, rows)
            except Exception as error:  # noqa: BLE001 - only the order is lost: `one` asks the same for each step, and hands the error on
                print(f"path-of-merges: no groups for {name}: {type(error).__name__}: {error}", flush=True)
                groups = [[number] for number in range(1, len(rows))]
            hand_out(name, groups)

        for name in self.wanted:
            self.pool.submit(first, name)
        return found


def end_of(output, lines=60):
    kept = [line for line in output.rstrip().split("\n") if line.strip(".sx ")]
    return "\n".join("      " + line for line in kept[-lines:])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--part", default="1/1", help="N/M: only the Nth of M shares of the tests, along the whole path")
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
    parser.add_argument("--list", action="store_true", help="make the path, run no test")
    parser.add_argument("--only", default="", metavar="PATTERN", help="only the tests with that in their name; to look at one fault")
    args = parser.parse_args(argv)
    match = re.fullmatch(r"([1-9][0-9]?)/([1-9][0-9]?)", args.part)
    if not match or int(match[1]) > int(match[2]):
        parser.error("--part is N/M")
    part, parts = int(match[1]), int(match[2])
    begun, bad = time.monotonic(), []
    short, why = short_way(ROOT) if parts > 1 else (False, "no --part was given")
    print(f"path-of-merges: {'SHORT' if short else 'whole'}: {why}", flush=True)
    with tempfile.TemporaryDirectory(prefix="relay-agent-path-") as tmp:
        directory = pathlib.Path(tmp)
        estate = Estate(directory)
        try:
            steps = list(walk(estate))
        except Stuck as error:
            print(f"FAIL the path stops at: {error}", flush=True)
            return 1
        print(f"path-of-merges: {len(steps)} commits, made in {time.monotonic() - begun:.0f} s", flush=True)
        for line in MISSING:
            print(f"path-of-merges: MISSING in the order: {line}", flush=True)
        if args.list:
            for number, (title, _) in enumerate(steps):
                print(f"{number:3} {title}")
            return 0
        # The path changes no test (`Tests.along` asks), so the tests of the last commit are those of every one.
        started = scripts_of(estate.root)
        every = {name: arguments for name, arguments in suite(estate.root).items()
                 if any(re.search(args.only, one) for one in (name, *started.get(name, ())))}
        mine = share(every, SECONDS, part, parts)
        for name in sorted(mine & started.keys()):
            print(f"path-of-merges: {name} starts {', '.join(started[name])}", flush=True)
        tests, spent = Tests(estate, directory, args.jobs, {name: every[name] for name in every if name in mine}), {}
        first = len(steps) - 1 if short else 0
        if short:
            print(f"path-of-merges: SHORT: this part runs its {len(mine)} tests on the last commit alone. LEFT OUT: these tests on "
                  f"the {first} commits before it. On the tree as it is, relay-agent-offline-check and script-tests run them", flush=True)
        try:
            along = tests.along([commit for _, commit in steps[first:]])
        except Stuck as error:
            print(f"FAIL {error}", flush=True)
            return 1
        for number, futures in enumerate(along, first):
            title, ran = steps[number][0], [done for done in (future.result() for future in futures.values()) if done]
            red = [(name, output) for name, status, output, _ in ran if status != 0]
            for name, _, _, seconds in ran:
                spent[name] = spent.get(name, 0) + seconds
            print(f"{'FAIL' if red else 'ok  '} {number:3} {title}: {len(ran)} ran, {len(futures) - len(ran)} would see nothing that "
                  f"changed ({time.monotonic() - begun:.0f} s)", flush=True)
            for name, output in red:
                name += f" (it starts {', '.join(started[name])})" if name in started else ""
                bad.append(f"{number} {title}: {name}")
                print(f"  RED {name}\n{end_of(output)}", flush=True)
        print("path-of-merges: seconds by test: " + ", ".join(f"{name} {spent[name]:.0f}" for name in sorted(spent, key=spent.get)[::-1]))
    print(f"path-of-merges: part {args.part}, {time.monotonic() - begun:.0f} s: "
          + (f"{len(bad)} red" if bad else f"every test green after {'the last step, NOT TESTED after the others' if short else 'every step'}")
          + (f"; the order is NOT WHOLE, {len(MISSING)} missing" if MISSING else ""))
    for line in bad:
        print(f"  {line}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
