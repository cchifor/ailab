#!/usr/bin/env python3
"""relay_agent_plan_review.py: put every plan that waits for approval in front of its approver, as a pull request.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-automation.md, "Approving a plan". Run by
.gitea/workflows/relay-agent-plan-review.yaml on main, every fifteen minutes and after every push that matters.

    printf '%s\\n' "$FORGE_TOKEN" | python scripts/relay_agent_plan_review.py --api URL --repo OWNER/NAME
    python scripts/relay_agent_plan_review.py --dry-run           print what it would do; needs no token

It reads the cluster's public report (scripts/relay_agent_report.py) and the committed tree, and keeps at most one
pull request open for each of these:

    relay-agent/approve-<workspace>   the approval lines (scripts/relay_agent_approval.py) of the plan that
                                      waits, with the plan's id, its hash and ITS WHOLE TEXT in the description
    relay-agent/clear-<workspace>     the same lines emptied, once the approved plan waits no more, and at once when the
                                      approval is not the one for what main has now (`clearings` below)
    relay-agent/forge-key             kubernetes/apps/relay-agent-source/forge.asc and what is generated from it, when the
                                      forge serves another public key of its merges than main has (ADR 0052, condition 8)
    relay-agent/host-release-key      docs/keys/relay-agent-host-release.pub, while main has none
    relay-agent/host-facts            kubernetes/infra/relay-agent-identity/host-facts.yaml and what is generated from
                                      it, when the cluster reports facts that main does not hold, and the host release
                                      the VM image is built from (`image_wanted` below)
    relay-agent/template-protection   template.protection of site.yaml: off when a VM that is there has to be replaced,
                                      on again when the new template exists
    relay-agent/vm-image              kubernetes/infra/relay-agent-identity/vm-agent-release.yaml and what is generated
                                      from it: the VM image that the cluster built, with the VM agent and its installer of
                                      the same Relay release (scripts/relay_agent_runtime.py, `next_release`)

MERGING IS THE APPROVAL, AND THIS TOOL CANNOT MERGE. An approval pull request carries the label `no-automerge` from
its first moment (ADR 0052): no bot merges one, whatever its reviews say; the owner does. Nobody copies a plan id: the reviewer reads the text in the
pull request and merges it, or does not. The pull requests with the release key and with the hosts' facts carry the label too:
later steps trust what those say.

AN APPROVAL IS PROPOSED ONLY WHEN ALL OF THIS HOLDS (`refusal` below); otherwise the reason is printed and an open
approval pull request of that workspace is CLOSED, because what it shows is no longer what waits:
  * the report is at most MAX_AGE old;
  * the waiting plan was made from the object's present spec, and its id is the one of the committed pin;
  * the object carries the hash of exactly the spec that is committed (relay-agent-iac/spec-sha256);
  * no approval stands for the workspace;
  * no plan waits for a workspace that comes before it (sdn, template, pool): the later one was made against what the
    earlier one is about to change, and its Flux unit is held as well;
  * the controller's readable text of THAT plan is there, whole, and reads as what it says (`unshowable` below);
  * for a network change: the notice was sent, its waiting time is over, every host's guard reports ready NOW.
An approval report that cannot be read, or that this tool does not understand, closes every open approval pull request and
fails the run. While a unit that makes the report is suspended (`REPORTERS`) there can be none, and the run says so and ends well.
With an approval on main that fits what is committed it fails there too: nobody can say whether that one is finished.
A plan whose text changed under the same id is another proposal: a new commit, with no check and no review.
THE KEY AND THE FACTS DO NOT WAIT FOR IT: the bootstrap of the hosts needs the key on main, and there is no plan, and so
no report, before it.

A BUILD IS REPEATED WITHOUT TYPING. The same report says what the image is and which release the host that writes the
build seed has applied. The image's release is proposed as long as no template exists: the first one, and after a build
that failed the newest one. A template that exists is replaced when main pins another relay release than it was built
from: that pull request is the decision, and nobody names a tag. Protected, a VM cannot be replaced, so its protection is
proposed off first, and on again at the end. Each is a pull request; each plan it leads to is approved like any other.

WHAT AGENTS RUN FROM is proposed when the image was built from the Relay release that main pins, and main names another
one. With VM sites on, the whole of `relay_agent_runtime.py check` must hold for the result, and it is held back otherwise:
above all while the hub is older than that release. Its merge replaces the agent's release, so it carries the label too.

THE FORGE'S KEY comes from the forge itself, over verified TLS, and from no report. A wrong one does no harm in silence: the
applier's source accepts one key and no other, so with a key that is not the forge's it refuses every merge of the forge, and
the alert fires.

WHAT IT CANNOT PROVE. Between two runs a plan can be replaced; the merged approval then names another spec's hash
and `relay_agent_approval.py check` fails on main. With the SAME pin the controller compares the id only, so a
commit that changes a spec closes the window by itself: this tool also runs on every push to main.
A CLEARING OF SUCH AN APPROVAL IS ALWAYS OFFERED, whatever waits and also without a report: main itself shows it. Nothing is
offered for approval meanwhile.
"""
import argparse
import base64
import datetime
import hashlib
import pathlib
import re
import sys
import tempfile
import unicodedata

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_approval as approval  # noqa: E402
import relay_agent_forge as forge_api  # noqa: E402
import relay_agent_guest_units as guest_units  # noqa: E402
import relay_agent_guards as guards  # noqa: E402
import relay_agent_host_facts as host_facts  # noqa: E402
import relay_agent_host_release as release  # noqa: E402
import relay_agent_report as report_api  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402
import relay_agent_site as site  # noqa: E402
import relay_agent_source as source  # noqa: E402

IAC = "kubernetes/apps/relay-agent-iac"
# The Flux object of each workspace unit, whose `path` says whether the unit or its teardown overlay is live.
FLUX = {unit: f"kubernetes/apps/clusters/ai/relay-agent-iac-{unit}.yaml" for unit in approval.UNITS}
KEY_FILE = "docs/keys/relay-agent-host-release.pub"
KEY_BRANCH = "relay-agent/host-release-key"
FACTS_BRANCH = "relay-agent/host-facts"
FORGE_KEY_BRANCH = "relay-agent/forge-key"
PROTECTION_BRANCH = "relay-agent/template-protection"
PROTECTION = re.compile(r"(?m)^(template:\n(?:(?:  .*)?\n)*?  protection: )(true|false)$")
TEMPLATE_WORKSPACE = "relay-agent-template"
IMAGE_STATES = ("none", "building", "failed", "template")
RUNS_BRANCH = "relay-agent/vm-image"
HOLD = "no-automerge"  # the review bots' absolute hold (ansible/roles/pr_reviewer)
MAX_AGE = datetime.timedelta(minutes=30)
# The units that make the approval report: the one that serves it, and the one whose change notice writes it.
REPORTERS = tuple(f"kubernetes/apps/clusters/ai/relay-agent-{unit}.yaml" for unit in ("release", "jobs"))
NETWORK_WORKSPACE = "relay-agent-sdn"  # a network change whatever the report says about it
PEM = re.compile(r"-----BEGIN PUBLIC KEY-----\n(?:[A-Za-z0-9+/=]{1,64}\n)+-----END PUBLIC KEY-----\n")


# What a report, or a tree, that is not as expected raises. Each means the same: what waits is not known.
NOT_KNOWN = (report_api.Problem, approval.Problem, host_facts.Problem, site.Problem, guest_units.Problem, release.ReleaseError,
             OSError, LookupError, TypeError, ValueError, AttributeError, yaml.YAMLError)


class Problem(Exception):
    """The tree or the report is not what this tool expects."""


class NoReport(Problem):
    """There is no approval report, or none of now."""


class Held(Exception):
    """This change may not be proposed now. The others are."""


# What ends the work on one pull request, or on all of them, with a word instead of a trace.
FAILURES = (Problem, forge_api.Problem, source.Problem, *runtime.PROBLEMS, *NOT_KNOWN)


def not_reporting(root):
    """The units of REPORTERS that main has suspended. With one of them off, no report is what has to be."""
    return [rel for rel in REPORTERS if yaml.safe_load((root / rel).read_text(encoding="utf-8"))["spec"].get("suspend") is True]


def teardown_live(root):
    """{unit: whether Flux applies its teardown overlay}, from the `path` of each Flux object."""
    live = {}
    for unit, rel in FLUX.items():
        path = yaml.load((root / rel).read_text(encoding="utf-8"), approval.LOADER)["spec"]["path"]
        if path not in (f"./{IAC}/{unit}", f"./{IAC}/teardown/{unit}"):
            raise Problem(f"{rel}: path {path!r} is neither the unit nor its teardown overlay")
        live[unit] = path == f"./{IAC}/teardown/{unit}"
    return live


def committed_state(root):
    """{workspace: (its committed state, whether that is a destroy)}, as Flux applies it. A destroy is approved in the
    teardown overlay, in the stage that asks for it. A workspace whose stage is still commented out there is the unit's
    own object, approved in the unit's file: the template loses its protection while the overlay is live already."""
    live = teardown_live(root)
    states = {teardown: approval.state(root / IAC, teardown) for teardown in (False, True)}
    found = {name: states[live[approval.unit_of(name)]][name] for name in approval.WORKSPACES}
    return {name: (state, state["destroy"]) for name, state in found.items()}


def _time(value):
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def check_report(report, now):
    """Raises unless the report is of its form and fresh."""
    if report.get("version") != 1 or not isinstance(report.get("plans"), list) \
            or not isinstance(report.get("approvals_to_clear"), list) or "guard_refusal" not in report:
        raise NoReport("the approval report is not of its form (or the change notice has never run)")
    updated = _time(report.get("updated_at"))
    if updated is None or updated > now + datetime.timedelta(minutes=5):
        raise NoReport("the approval report carries no usable time")
    if now - updated > MAX_AGE:
        raise NoReport(f"the approval report is of {report['updated_at']}: the change-notice CronJob does not run")


def refusal(name, row, committed, guard, now, closed=True):
    """Why no approval of ROW may be proposed, or None."""
    if committed["approve"]:
        return "an approval stands already"
    if committed["plan_id"] is None:
        return "plan_commit is not set"
    if not closed:
        return approval.GENERATION_OPEN
    if row.get("current") is not True:
        return "the object changed after the plan was made: a new plan is on its way"
    if row.get("plan") != committed["plan_id"]:
        return f"the plan {row.get('plan')} is not one of the committed pin ({committed['plan_id']})"
    if row.get("spec_sha256") != committed["sha256"]:
        return "the plan was made from another spec than the committed one (Flux has not applied main yet)"
    if not isinstance(row.get("text"), str) or not row["text"].strip():
        return f"its text cannot be shown: {row.get('text_missing') or 'missing'}"
    if unshowable(row["text"]):
        return f"its text cannot be shown: control characters ({unshowable(row['text'])})"
    if name == NETWORK_WORKSPACE or row.get("network_change") is not False:
        if guard is not None or row.get("refusal") is not None:
            return f"the hosts' SDN guard is not ready: {guard or row.get('refusal')}"
        earliest = _time(row.get("earliest_apply"))
        if earliest is None:
            return "the notice of the network change was not sent"
        if now < earliest:
            return f"the notice runs until {row['earliest_apply']}"
    return None


def unshowable(text):
    """The first character of TEXT with which a line can read differently from what it says, by its number, or None: a control
    character but newline and tab, a direction mark or another format character, a line or paragraph separator, half a pair. Such
    a text is refused and not rewritten: what is shown stays what the controller stored."""
    bad = next((c for c in text if c not in "\n\t" and unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")), None)
    return bad and f"U+{ord(bad):04X} in line {text[:text.index(bad)].count(chr(10)) + 1}"


def fence(text):
    """TEXT as one code block that nothing inside it can end."""
    ticks = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{ticks}text\n{text.rstrip()}\n{ticks}"


def approve_body(name, row, committed, teardown):
    what = "DESTROY plan" if teardown else "plan"
    lines = [
        f"**Merging this approves the {what} below of `{name}`. Closing it, or leaving it open, approves nothing.**", "",
        f"- plan id: `{committed['plan_id']}` (every plan of this pin has this id; the hash says which one)",
        f"- pinned commit of main: `{committed['pin']}`",
        f"- hash of the spec it was made from: `{committed['sha256']}`",
    ]
    if name == NETWORK_WORKSPACE or row.get("network_change") is not False:
        lines += [f"- network change: the notice was sent, its waiting time ended {row['earliest_apply']}, "
                  f"hosts reporting the SDN guard ready at the notice: {row.get('guard_ready_hosts')}"]
    lines += ["", "The change is three lines: `approvePlan`, its annotation, and a number that goes up. Read the plan, not the id. When the plan "
              "is replaced, this pull request is closed or rewritten by itself.", "",
              "## The plan, as the controller stored it", "", fence(row["text"]), ""]
    return "\n".join(lines)


def decide(root, report, now):
    """-> ({branch: action} to have open for what waits, [what is not proposed and why])."""
    found = committed_state(root)
    committed, teardown_of = ({name: pair[index] for name, pair in found.items()} for index in (0, 1))
    wanted, notes, seen = {}, [], set()
    closed, wrong = approval.generation_closed(root / IAC), approval.outdated(root / IAC)
    order = list(approval.WORKSPACES)
    waiting = {row.get("name") for row in report["plans"] if isinstance(row, dict)}
    for row in report["plans"]:
        name = row.get("name") if isinstance(row, dict) else None
        if name not in committed or name in seen:
            raise Problem("the approval report names a workspace that does not exist, or one twice")
        seen.add(name)
        teardown = teardown_of[name]
        why = refusal(name, row, committed[name], report["guard_refusal"], now, closed)
        # A destroy goes the other way round, one stage per commit, so there is only ever one of them.
        earlier = [other for other in order[:order.index(name)] if other in waiting and not teardown]
        if not why and earlier:
            why = f"a plan of {earlier[0]} waits, which comes first"
        if not why and wrong:
            why = f"main holds an approval that is not for what it has now ({wrong[0][0]}), which is cleared first"
        if why:
            notes.append(f"{name}: a plan waits and is not proposed: {why}")
            continue
        wanted[f"relay-agent/approve-{name}"] = {
            "verb": "approve", "name": name, "teardown": teardown, "labels": (HOLD,),
            "title": f"approve({name}): the {'destroy ' if teardown else ''}plan at {committed[name]['pin'][:10]}",
            "body": approve_body(name, row, committed[name], teardown),
            "about": f"{row['plan']}\n{row['text']}"}
    finished = []
    for entry in report["approvals_to_clear"]:
        name = str(entry).rpartition("/")[2]
        if name not in committed:
            raise Problem("the approval report names a workspace that does not exist")
        if name not in seen and committed[name]["approve"]:
            finished.append((name, teardown_of[name]))
    return {**wanted, **clearings(root, finished)}, notes


def clearings(root, finished=()):
    """{branch: action} for the approvals that have to go, each a (workspace, whether in the teardown overlay): the FINISHED ones,
    whose plan waits no more, and every one that `approval.outdated` names. The second kind is seen in the tree alone, whatever
    plan waits and also without a report. While one of them stands the check of the committed tree is red, on main and on every pull
    request, so each clearing takes all of them with it: one that left another behind could never be merged. The reason is not the
    same for all of them: the list of `approval.problems` names it, and the words around it hold for each."""
    wrong, wanted = approval.outdated(root / IAC), {}
    said = [f"- {line}" for line in approval.problems(root / IAC)] if wrong else []
    for name, teardown in (*finished, *wrong):
        if f"relay-agent/clear-{name}" in wanted:
            continue
        gone = tuple(dict.fromkeys([(name, teardown), *wrong]))
        body = []
        if (name, teardown) not in wrong:
            body = [f"No plan of `{name}` waits any more: the approved one was applied, or its apply failed (the "
                    "Terraform object's Ready condition says which). An approval that stays would also approve a "
                    "later drift plan of the same pin."]
        if wrong:
            body += ["An approval on main breaks the rules of `scripts/relay_agent_approval.py`:", "\n".join(said),
                     "If Flux applies an object whose approval names another spec, the API server refuses it: nothing of that unit is "
                     "applied then, and the cluster keeps what it had, an approval that it took before included. After this clearing "
                     "a plan is offered for approval as soon as nothing else holds it back."]
        body += ["This empties " + ("the approval" if len(gone) == 1 else "these approvals together: " + ", ".join(
            f"`{one}`" + (" (its destroy)" if torn else "") for one, torn in gone)) + " and changes nothing else."]
        wanted[f"relay-agent/clear-{name}"] = {
            "verb": "clear", "name": name, "approvals": gone, "body": "\n\n".join(body),
            "title": f"clear({name}): the approval of {approval.state(root / IAC, teardown)[name]['approve'] or 'no plan'}"}
    return wanted


def records(root, key=None, facts=None, release_tag=None):
    """{branch: action} for the public records main should hold. KEY and FACTS are what the signer reports, its public key
    and the hosts' facts, each None while it has not; RELEASE_TAG is the host release `image_wanted` found."""
    wanted, path = {}, root / KEY_FILE
    if key is not None:
        if not PEM.fullmatch(key):
            raise Problem("the report's public key is not one PEM public key")
        if not path.is_file():
            # As the owner bootstrap computes and prints it: over the key itself (DER), not over the text around it.
            digest = hashlib.sha256(base64.b64decode("".join(key.splitlines()[1:-1]))).hexdigest()
            wanted[KEY_BRANCH] = {
                "verb": "key", "key": key, "labels": (HOLD,), "title": "docs(keys): the public key of the host-tier releases",
                "body": "The public half of the key OpenBao made for the in-cluster release signer, read from the "
                        f"cluster over verified TLS.\n\nSHA-256 fingerprint: `{digest}`\n\nThe hosts pin this key and from then on "
                        "trust what the cluster signs with it. Do not take the fingerprint from here: "
                        "`scripts/relay-agent-owner-bootstrap.sh host` reads the key from OpenBao with a login of its own "
                        "and refuses another one. Every signature is checked against this "
                        "file before a signature tag is pushed. The key is public."}
        elif path.read_text(encoding="ascii") != key:
            raise Problem(f"the cluster signs with another key than {KEY_FILE}: a rotation, or a replaced key. "
                          "Nothing is proposed (docs/runbooks/relay-agent-automation.md, \"Rotation\")")
    new = facts_wanted(root, facts, release_tag)
    if new is not None:
        wanted[FACTS_BRANCH] = {"verb": "facts", "facts": new, "labels": (HOLD,), "body": facts_body(host_facts.committed(root), new),
                                "title": "chore(relay-agent): record the host facts"}
    return wanted


def days_wanted(root):
    """{the report's word for it: the day} of the Ubuntu image and of the packages that main asks for, as the run that finds the template
    writes them. Without a state of Ubuntu's archives the second one is `none`, an answer like a date."""
    image = yaml.safe_load((root / site.INPUTS).read_text(encoding="utf-8"))["image"]
    days = site.job.image_days({"image_url": image["url"], "apt_snapshot": image["apt_snapshot"]})
    return {"ubuntu": days[site.job.IMAGE_UBUNTU], "packages": days[site.job.IMAGE_PACKAGES]}


def stands(root, report):
    """Why the image of the record is not the finished template of what main asks for, or None. The record stays when a build
    begins or fails, so it alone does not say that there is a template: the state does, and the host release it was built from.
    The same host release can be built again from a newer Ubuntu image or with newer packages, and the two days tell those apart. Until a
    run has found the new template the report is still of the one that is gone. A day that is not there is waited for: every run that
    finds the template writes both."""
    said, have = report.get("image") or {}, host_facts.committed(root)["image_release_tag"]
    if teardown_live(root)["vm"]:
        return "the VMs are being torn down"
    if said.get("state") != "template":
        return f"the image's state is {said.get('state')}"
    if not have or said.get("release") != have:
        return f"it is of host release {said.get('release')}, and main records {have or 'none'}"
    if guest_units.named(root, have) != guest_units.pinned(root):
        return f"{have} has another Relay release than main pins, whose own image comes next"
    for key, day in days_wanted(root).items():
        if said.get(key) != day:
            return f"the last report is of a template with the day {said.get(key) or 'not said'} ({key}), and main asks for {day}"
    return None


def runs_wanted(root, report):
    """What agents in VMs should run from -> ({branch: action}, [why the finished image is not proposed]). None for the first
    while the image's state cannot be read, or while the report says that a template stands and has a null for its name: what is open then
    stays open. That comes first, because such a report names no image either. One without that member is from before there was an image."""
    image, state = image_of(report), (report.get("image") or {}).get("state")
    if state is None:
        return None, []
    if image is None and state == "template" and "built_image" in report:
        return None, ["the VM image: a template stands, and the report does not name it. What is open about it stays"]
    if image is None:
        return {}, []
    why = stands(root, report)
    if why:
        return {}, [f"the VM image {image['template_name']} is not proposed: {why}"]
    new, why = runtime.next_release(root, image)
    notes = [f"the VM image {image['template_name']} is not proposed: {why}"] if why else []
    if new is None:
        return {}, notes
    return {RUNS_BRANCH: {"verb": "image", "release": new, "labels": (HOLD,),
                          "title": f"feat(relay-agent): agents run from {new['guest_image.name']}, relay {new['relay.version']}",
                          "body": image_body(runtime.release_of(root), new, [row["name"] for row in runtime.approvals(root)])}}, notes


def image_of(report):
    """The finished VM image the report names, or None. A report from before it had one names none."""
    image = report.get("built_image")
    if image is not None and (not isinstance(image, dict) or set(image) != {"template_name", "image_digest", "relay_commit"}
                              or not all(isinstance(value, str) for value in image.values())):
        raise Problem("the approval report's VM image is not of its form")
    return image


def image_body(have, new, approved):
    return ("**Merging this decides that agents in VMs run from this image, with the VM agent and the installer of the same Relay "
            "release.** While the unit relay-agent-runtime is on, the installer's Job then runs again and replaces the agent.\n\n"
            "The image is the one that the cluster built and sealed; the other digests were verified by signature when the release was "
            "pinned. Nobody copied them.\n\n") + what_moves(have, new, approved)


def what_moves(have, new, approved):
    """What runs now and what will, value for value, and what that means for an approved site."""
    lines = ["| | now | with this |", "| --- | --- | --- |"]
    lines += [f"| {name} | `{have[name] or 'none'}` | `{new[name]}` |" for name in new]
    if approved:
        lines += ["", f"**It pairs {', '.join(f'`{name}`' for name in approved)} anew.** The hub keeps the image that a site was "
                  "approved with, so this raises `agent_site.attempt`: the installer makes another key, and the approval of it comes as "
                  "the pull request `relay-agent/site-approval`. **BEFORE MERGING remove the agent that runs there, with its "
                  "workspace, in the hub.** After it the owner approves the site and its policy again "
                  "(docs/runbooks/relay-agent-runtime.md, \"Pairing anew\")."]
    return "\n".join(lines) + "\n"


def forge_key(root, served):
    """{branch: action} for the public key of the forge's merges. SERVED is what the forge answers, None when it has none."""
    committed = (root / source.KEY).read_text(encoding="utf-8")
    if served is None or served == committed:
        return {}
    new, old = source.fingerprint(served), source.pinned(committed)
    return {FORGE_KEY_BRANCH: {
        "verb": "forge-key", "key": served, "labels": (HOLD,), "title": "chore(relay-agent): the public key of the forge's merges",
        "body": f"The public half of the key the forge signs its merges with (docs/runbooks/gitea-merge-signing.md), as it serves "
                f"it. The key is public.\n\nFingerprint: `{new}`\n\n"
                + (f"**It REPLACES `{old}`.** Merge it only if the forge was given another key on purpose. The cluster refuses it "
                   "until the step in docs/runbooks/relay-agent-applier.md, \"Another key of the forge\", is done.\n\n" if old else "")
                + "The Relay agent VM applier reads main only while its head has a good signature of this key, and of no other "
                "(ADR 0052, condition 8). So the merges themselves prove it: with another key the source stops and "
                "RelayAgentSourceUnverified fires.\n"}}


def image_wanted(root, report, releases):
    """What the image needs next -> ({"tag": the host release to record} or {"protection": what it has to be} or {}, or
    None when that is not known, [what waits, and for what]). RELEASES is {sequence: tag} of the signed releases.

    A release is good for an image when the host that writes the build seed HAS APPLIED it (so it was published, and the
    seed is there) and when its commit pins the relay release main pins. An open protection and the plan it leads to come
    before the new release: a plan that replaces a protected VM fails."""
    image, have = report.get("image"), host_facts.committed(root)["image_release_tag"]
    if teardown_live(root)["vm"]:
        return {}, []
    if not isinstance(image, dict) or image.get("state") not in (None, *IMAGE_STATES):
        return None, ["image: the report does not say what the image is"]
    state, about = image.get("state"), image.get("release")
    inputs = yaml.load((root / site.INPUTS).read_text(encoding="utf-8"), approval.LOADER)
    protected = inputs["template"]["protection"] is not False
    pinned, tag, why = guest_units.pinned(root), releases.get(image.get("applied_sequence")), None
    if tag is None:
        why = "the host has applied no release the signer signed"
    elif pinned is None or guest_units.named(root, tag) != pinned:
        why = f"{tag}, which the host has applied, does not have the relay release main pins: a new host release is needed"
    elif tag == have:
        why = f"{tag} is the newest release the host has applied: a new host release is needed"
    if not have:
        return ({}, [f"image: no release is proposed: {why}"]) if why else ({"tag": tag}, [])
    rebuild = pinned is not None and guest_units.named(root, have) != pinned
    if state is None:
        return None, ["image: what it is cannot be read now"]
    # `building` is the word of the last run that saw the build VM. The next ones follow the build to its end and say so. While they find
    # no VM of what main names in the pool, the word stays and this waits too: that VM comes with its plan, or it was there and is gone.
    if state == "building" or (about not in (None, have)):
        return {}, [f"image: {'a build runs' if state == 'building' else f'{have} is recorded and its build VM is awaited'}"]
    planned = (TEMPLATE_WORKSPACE in [row.get("name") for row in report["plans"] if isinstance(row, dict)]
               or bool(committed_state(root)[TEMPLATE_WORKSPACE][0]["approve"]))
    if state == "template" and not rebuild:
        if protected:
            return {}, []
        if planned:  # the plan that takes it off, or one that replaces the template: the protection would change what is approved
            return {}, ["image: the template's protection comes back when no plan of it waits and no approval stands"]
        # The report says what the last run of the CronJob found. Right after the plan for another image that is still the template that is
        # gone, and its two days tell the two apart. So both have to be there, and to be those of the image that main asks for; `none` is an
        # answer like a date. One that is not there is waited for: every run that finds the template main asks for writes both. When none
        # does, the alert RelayAgentVmImageAgeUnknown comes.
        days = site.job.image_days({"image_url": inputs["image"]["url"], "apt_snapshot": inputs["image"]["apt_snapshot"]})
        for key, label, what in (("ubuntu", site.job.IMAGE_UBUNTU, "the Ubuntu image"), ("packages", site.job.IMAGE_PACKAGES, "the packages")):
            if not image.get(key):
                return {}, [f"image: the last report does not say the day of {what} in the template: its protection waits until a run that "
                            "finds the template has written it"]
            if image[key] != days[label]:
                return {}, [f"image: main names {what} of {days[label]}, the last report is of a template with others, and the new one is "
                            "awaited"]
        return {"protection": True}, []
    if state == "none" and not rebuild:
        return {}, []
    if state != "failed" and why:
        return {}, [f"image: another relay release is pinned and no new image can be built yet: {why}"]
    if protected:
        return {"protection": False}, []
    if planned:
        return {}, ["image: the plan that takes the protection off is not applied and cleared yet"]
    return ({}, [f"image: the build of {have} is over without an image: {why}"]) if why else ({"tag": tag}, [])


def protection_action(value):
    why = ("The build VM or template that is there has to be replaced: its build failed, or main pins another relay release "
           "than it was built from. Proxmox refuses to remove a protected VM, so its protection goes first. When that plan "
           "is approved, applied and cleared, the new host release is proposed.\n\nNo VM may be a linked clone of the "
           "template any more when it is replaced: Proxmox refuses that too." if value is False else
           "The new template exists. Its protection comes back: nothing removes it by mistake.")
    return {"verb": "protection", "value": value, "labels": (HOLD,),
            "title": f"chore(relay-agent): the template's protection {'on' if value else 'off'}",
            "body": f"{why}\n\nMerging this applies nothing: the plan it leads to is offered for approval in a pull request of "
                    "its own.\n"}


def facts_wanted(root, facts, release_tag=None):
    """The facts main should hold, or None when it holds them."""
    have = host_facts.committed(root)
    new = dict(have)
    if facts is not None:
        reported = host_facts.reported(facts)
        # A second reading of the same facts is no change.
        if any(reported[key] != have[key] for key in host_facts.REPORTED if key != "captured_at"):
            new.update(reported)
    if release_tag is not None:
        new["image_release_tag"] = release_tag
    return None if new == have else new


def facts_body(have, new):
    lines = ["Public facts, as the cluster reports them over verified TLS "
             "(docs/runbooks/relay-agent-automation.md, \"Host facts\"). Nobody copied them; read them before you merge.", ""]
    for key in host_facts.KEYS:
        if new[key] == have[key]:
            continue
        shown = new[key]
        if key == "proxmox_ca_certificate":
            digest = hashlib.sha256(base64.b64decode("".join(shown.splitlines()[1:-1]))).hexdigest()
            shown = f"certificate with SHA-256 fingerprint {digest}"
        lines.append(f"- `{key}`: {shown if isinstance(shown, str) else ', '.join(shown)}"
                     + (" (**REPLACES** another value)" if have[key] and key != "captured_at" else ""))
    if new["image_release_tag"] != have["image_release_tag"]:
        lines += ["", "`image_release_tag` is the host release the VM image is built from: the newest one that the host with "
                  "the build seed has applied, and its commit pins the relay release main pins."
                  + (" It replaces the VM that is there, whose build failed or is of another relay release."
                     if have["image_release_tag"] else "")]
    lines += ["", "The certificate decides which server the applier's runners and the Jobs hand a Proxmox token to: the "
              "owner bootstrap read it from /etc/pve on the node and checked that the node's API answers with a "
              "certificate it signed. The bootstrap prints the same fingerprint.",
              "Merging this applies nothing. The files generated from these facts are in the same commit."]
    return "\n".join(lines) + "\n"


def signed_releases(signatures):
    """{sequence: tag} of the releases the signer reports as signed."""
    rows = {}
    for tag, message in signatures.items():
        manifest = release.decode_signature_message(message)[0]
        if manifest["tag"] != tag:
            raise Problem("the report names a signature under another tag")
        rows[manifest["sequence"]] = tag
    return rows


# What moves with the release that runs. The pair is there because it is over when another release takes its place.
RUNS_FILES = {runtime.RELEASE, runtime.RELEASE_PART, guest_units.PAIR, site.guards.GUARDS, site.guards.AGENT_GUARDS, site.INPUTS, *runtime.RENDERED}


def run_from(tree, new):
    """Have agents in VMs run from NEW (scripts/relay_agent_runtime.py, `next_release`), with everything that follows from it."""
    runtime.take_release(tree, new)
    runtime.pair_anew(tree)  # an approved site keeps its image: another one is another pairing, with another key
    site.render(tree, site.Behind(site.Git(tree)))  # the admission guards admit the two images by digest
    runtime.render(tree)


def edit(tree, action):
    """Make the action's change in a checkout and prove that it is only that. -> the changed paths."""
    if action["verb"] == "key":
        path = tree / KEY_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(action["key"].encode("ascii"))
        return [KEY_FILE]
    if action["verb"] == "forge-key":
        (tree / source.KEY).write_bytes(action["key"].encode("ascii"))
        site.render(tree, site.Behind(site.Git(tree)))
        changed = forge_api.git(tree, "diff", "--name-only").split()
        if sorted(changed) != sorted((source.KEY, guards.GUARDS)):
            raise Problem(f"the forge's key changed something else, or nothing: {changed}")
        return changed
    if action["verb"] == "facts":
        (tree / host_facts.FILE).write_bytes(host_facts.text(action["facts"]).encode("utf-8"))
        # The copies, with the pin left where it is: another pull request moves it. The tag's commit is Git's.
        site.render(tree, site.Behind(site.Git(tree)))
        runtime.render(tree)  # the VM site's input holds the API's CA too, and reads what the line above wrote
        changed = forge_api.git(tree, "diff", "--name-only").split()
        strange = sorted(set(changed) - {host_facts.FILE, *site.GENERATED, *runtime.RENDERED})
        if strange or host_facts.FILE not in changed:
            raise Problem(f"the host facts changed something else, or nothing: {strange}")
        left = approval.problems(tree / IAC)
        if left:
            raise Problem("the host facts change what a standing approval covers: clear it first")
        return changed
    if action["verb"] == "image":
        run_from(tree, action["release"])
        left = runtime.check(tree)[0]
        if left:
            raise Held("; ".join(left))
        changed = forge_api.git(tree, "diff", "--name-only").split()
        strange = sorted(set(changed) - RUNS_FILES)
        if strange:
            raise Problem(f"the release that runs changed something else: {strange}")
        return changed
    if action["verb"] == "protection":
        path = tree / site.INPUTS
        text, count = PROTECTION.subn(lambda m: m[1] + str(action["value"]).lower(), path.read_bytes().decode("utf-8"))
        if count != 1:
            raise Problem(f"{site.INPUTS}: template.protection is not there exactly once")
        path.write_bytes(text.encode("utf-8"))
        site.render(tree, site.Behind(site.Git(tree)))
        changed = forge_api.git(tree, "diff", "--name-only").split()
        strange = sorted(set(changed) - {site.INPUTS, *site.GENERATED})
        if strange or site.INPUTS not in changed:
            raise Problem(f"the protection changed something else, or nothing: {strange}")
        if approval.problems(tree / IAC):
            raise Problem("the protection changes what a standing approval covers: clear it first")
        return changed
    approve = action["verb"] == "approve"
    before = approval.problems(tree / IAC) if approve else []  # a clearing is the way out of exactly that
    if before:
        raise Problem("main itself breaks the approval rules: " + "; ".join(before))
    lines = {}
    for name, teardown in ((action["name"], action["teardown"]),) if approve else action["approvals"]:
        have = approval.state(tree / IAC, teardown)[name]
        approval.set_approval(name, approve, tree / IAC, teardown)  # re-checks
        own = f"{IAC}/{approval.WORKSPACES[name]}"
        lines.setdefault(own, 1)  # the number that goes up; the two values are there or in the overlay
        place = f"{IAC}/teardown/{approval.unit_of(name)}/kustomization.yaml" if teardown else own
        lines[place] = lines.get(place, 0) + (2 if approve else bool(have["approve"]) + bool(have["annotation"]))
    if sorted(forge_api.git(tree, "diff", "--numstat").splitlines()) != sorted(f"{n}\t{n}\t{rel}" for rel, n in lines.items()):
        raise Problem(f"the edit is not exactly the three lines of an approval: {lines}")
    return sorted(lines)


APPROVALS, CLEARINGS = r"relay-agent/approve-[a-z-]+", r"relay-agent/clear-[a-z-]+"


def carry_out(forge, root, wanted, close_reason, only, push=None):
    """Close what is open, of the branches ONLY names (a pattern) and not wanted, then open or refresh what is wanted.
    -> ([lines to print], the first failure or None).

    A failure holds up no other branch. And a proposal that could not be brought up to date is closed, whatever it is for: it shows
    what was true at an earlier run, and its merge would do what is true now. A clearing stays open: it takes an approval away, and
    that is right whatever its text says."""
    done, failed = [], None
    ours = re.compile(only)

    def close(branch, reason):
        nonlocal failed
        try:
            if forge_api.withdraw(forge, root, branch, reason, push):
                done.append(f"{branch}: closed")
        except FAILURES as error:
            failed = failed or error
            done.append(f"{branch}: NOT closed: {error}")

    for branch in sorted(forge.open_pulls()):
        if ours.fullmatch(branch) and branch not in wanted:
            close(branch, close_reason)
    for branch, action in sorted(wanted.items()):
        try:
            with tempfile.TemporaryDirectory(prefix="relay-agent-review-") as tmp:
                tree = pathlib.Path(tmp) / "tree"
                forge_api.git(root, "worktree", "add", "--quiet", "--detach", str(tree), "HEAD")
                try:
                    paths = edit(tree, action)
                    result = forge_api.propose(forge, tree, branch, action["title"], action["body"], paths, push,
                                               action.get("labels", ()), action.get("about", ""))
                finally:
                    forge_api.git(root, "worktree", "remove", "--force", str(tree))
            done.append(f"{branch}: {result}")
        except Held as why:
            done.append(f"{branch}: held back: {why}")
            close(branch, f"Closed by the automation, held back: {why}")
        except forge_api.NotMarked as error:
            failed = failed or error
            done.append(f"{branch}: {error}")
        except FAILURES as error:
            failed = failed or error
            done.append(f"{branch}: not brought up to date: {error}")
            if action["verb"] != "clear":
                close(branch, "Closed by the automation: it could not be brought up to date, so it may show something else than its "
                              "merge would do. It opens again when that works.")
    return done, failed


def signer_report(where):
    """(its public key or None, the hosts' facts or None, the signed releases) as the signer reports them; what it
    has not written yet is simply not there, and holds no plan back."""
    try:
        key = report_api.fetch("/v1/public-key.pem", where).decode("ascii")
    except (report_api.Problem, UnicodeDecodeError):
        key = None
    try:
        facts = report_api.fetch_json("/v1/host-facts.json", where)
    except report_api.Problem:
        facts = None
    try:
        signatures = report_api.fetch_json("/v1/signatures.json", where)
    except report_api.Problem:
        signatures = {}
    return key, facts, signed_releases(signatures)


def main(argv=None, stdin=None, opener=None, root=ROOT, now=None, where=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--api")
    parser.add_argument("--repo")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.dry_run and not (args.api and args.repo):
        parser.error("--api and --repo are required without --dry-run")
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        forge = None
        if not args.dry_run:
            forge = forge_api.Forge(args.api, args.repo, (stdin or sys.stdin).readline().rstrip("\r\n"), opener)
        kept, read, wanted, notes, waits, unknown, broken, failed = {}, [], {}, [], [], None, None, None
        try:
            key, facts, releases = signer_report(where)
            kept = records(root, key, facts)
            # What the signer did not say now may still be missing on main: only what it said closes a pull request.
            read = [KEY_BRANCH] if key is not None else []
            report = report_api.fetch_json("/v1/approvals.json", where)
            check_report(report, now)
            wanted, notes = decide(root, report, now)
            try:
                image, waits = image_wanted(root, report, releases)
            except guest_units.Problem as error:  # a release that this clone does not have: it holds no plan back
                image, waits = None, [f"image: {error}"]
            notes += waits
            if image is not None:
                kept = records(root, key, facts, image.get("tag"))
                if "protection" in image:
                    kept[PROTECTION_BRANCH] = protection_action(image["protection"])
                read += [PROTECTION_BRANCH] + ([FACTS_BRANCH] if facts is not None else [])
            try:
                runs, held = runs_wanted(root, report)
            except Exception as error:  # neither does a broken record of the image, whatever breaks: what is open stays as it is
                runs, held, broken = None, [], error if isinstance(error, FAILURES) else Problem(f"the VM image: {type(error).__name__}: {error}")
            notes += held
            waits = [*waits, *held]  # a request that is closed below names the reasons of both
            if runs is not None:
                kept.update(runs)
                read.append(RUNS_BRANCH)
        except (Problem, *NOT_KNOWN) as error:
            unknown = error
            wanted, notes = {}, []
            try:
                wanted = clearings(root)
            except (Problem, *NOT_KNOWN) as unreadable:  # main itself: no missing report explains that
                unknown = unreadable
        for line in notes:
            print(f"relay_agent_plan_review: {line}")
        if args.dry_run:
            for branch, action in sorted({**kept, **wanted}.items()):
                print(f"relay_agent_plan_review: would open {branch}: {action['title']}")
        else:
            if unknown is None:
                reason, about = "this no longer describes what waits. " + " ".join(notes), f"{APPROVALS}|{CLEARINGS}"
            else:  # What waits is not known, so no approval that is open may be taken for it. A clearing stays.
                reason, about = f"{type(unknown).__name__}: {unknown}. It opens again when the plan is known.", APPROVALS

            def carry(actions, why, only):
                nonlocal failed
                lines, error = carry_out(forge, root, actions, f"Closed by the automation: {why}", only)
                failed = failed or error
                for line in lines:
                    print(f"relay_agent_plan_review: {line}")

            carry(wanted, reason, about)
            carry(kept, " ".join(["main holds it, or something else goes before it.", *waits]), "|".join(read) or r"(?!)")
            # Last: a forge without a usable key holds back no plan.
            carry(forge_key(root, forge.signing_key()), "main holds the forge's key, or the forge has none.", FORGE_KEY_BRANCH)
        failed = failed or broken
        if unknown is not None:
            # Suspending a unit takes nothing away: an approval that stands may be a finished one, and only a report says so. For one
            # that no longer fits, the clearing is offered already. A workspace may hold two, one of them in the teardown overlay:
            # the clearing of the other one does not empty the one that Flux applies.
            cleared = {pair for action in wanted.values() for pair in action["approvals"]}
            off = (not_reporting(root) if isinstance(unknown, (NoReport, report_api.Problem))
                   and not any(state["approve"] and (name, teardown) not in cleared
                               for name, (state, teardown) in committed_state(root).items()) else [])
            if not off:
                raise unknown
            print(f"relay_agent_plan_review: no plan can wait for approval while {' and '.join(off)} is suspended ({unknown})")
        elif not kept and not wanted and not notes and broken is None:
            print("relay_agent_plan_review: no plan waits and no approval is left standing")
        if failed is not None:
            raise failed
        return 0
    except FAILURES as error:
        print(f"relay_agent_plan_review: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
