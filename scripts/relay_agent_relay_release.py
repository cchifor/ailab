#!/usr/bin/env python3
"""relay_agent_relay_release.py: propose the Relay release that the next agent VM image is built from.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-runtime.md, "Inputs". Run by
.gitea/workflows/relay-agent-relay-release.yaml on main: after the merge that moves the hub's image, by hand, and every hour while
the hub has VM sites.

    printf '%s\\n' "$FORGE_TOKEN" | python3 scripts/relay_agent_relay_release.py --api URL --repo OWNER/NAME
    python3 scripts/relay_agent_relay_release.py --dry-run        print what it would do; needs no token

`relay_artifact` of ansible/relay-agent-vm-image-inputs.yml is a digest out of the receipt of a release. This tool reads the
registry instead, so nobody copies it: it takes the newest release that has a guest artifact, does on a checkout of main what
.gitea/workflows/relay-agent-guest-units.yaml does with a digest that a person typed (fetch, signatures, what follows, the
checks), and keeps one pull request `relay-agent/relay-release` open with the result. ONE FILE'S ONE LINE IS THE DECISION, and
merging is the approval: it asks for a new VM image. What agents run from changes only with the next pull request, when that image
is built (scripts/relay_agent_plan_review.py). The label `no-automerge` leaves the merge to the owner.

WHICH RELEASE: the newest that is signed. While VM sites are on, the newest that is not newer than the hub: the hub goes first, and the
image of a newer release could not be used. Never one older than the pinned one. The tag in the registry only says where to look, and
whoever may push can move one: the release that the signed artifact names has to be the tag's, or the run fails.

A run that nobody signed waits, and the line says so: the operator signs after publication. The next older one is looked at meanwhile,
because a release that failed after its push left a tag too. A check that did not run, a registry without its releases, and a release
that does not fit the image role fail the run, with the reason: the role changes first (docs/runbooks/relay-agent-vm-image.md, "The
relay release").

THE VM IMAGE STAYS WHEN IT CAN. When the cluster reports a finished image of the pinned release, and the newer release has the same turn
driver and the same harness versions in the guest, the pin stays where it is. The proposal then names the PAIR (vm-agent-pair.yaml) and has
the newer agent run from the image that stands, all in one merge: no build, no plan. In that case the cluster's report is read, and a
report that cannot be read, or that has the finished template without its name, fails the run, because the other proposal costs a new image.
So does a guest artifact that main pins and that is gone or not signed: a person has to see that.

A RELEASE WITHOUT A VM AGENT is good for the image and for the gates, so it is proposed, and the text says what it lacks. Which release has
one is in the signing contract (scripts/relay-image-sign.py). A change that gives the pinned release one there brings its values itself: the
job relay-agent-site-render prints them on that pull request.

A PULL REQUEST THAT SOMEBODY CLOSED IS AN ANSWER: the same digest is not proposed again, also while one for another digest is open. Whoever
wants it after all opens it again, or deletes its branch. While another one is open on that branch, that one is closed first.

It reads the registry without a credential, runs cosign in a container that holds the public key alone, and CANNOT MERGE.
"""
import argparse
import datetime
import os
import pathlib
import re
import subprocess
import sys
import tempfile

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_forge as forge_api  # noqa: E402
import relay_agent_guest_units as units  # noqa: E402
import relay_agent_plan_review as review  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402

BRANCH = "relay-agent/relay-release"
CLOSED = "Closed by the automation"  # so each comment begins that the automation leaves on what it closes, here and in relay_agent_forge.py
# The login and the id under which the forge shows what a workflow writes with its own token. scripts/gitea-owner-merge.sh has the login too.
ACTIONS_USER, ACTIONS_ID = "gitea-actions", -2
MODULE = "kubernetes/infra/relay-agent-template/main.tf"  # `former_rootfs`: the files of former releases, which the applier may not delete
LOOK = 3  # how many runs above the pinned release are looked at, the newest first: each one is a download
# The suites that read what follows from the digest: the ones the workflow of a typed digest runs before it prints its patch.
SUITES = ("relay_agent_guest_units", "relay_agent_vm_build_seed", "relay_agent_vm_image", "relay_agent_jobs_manifests")


class Problem(Exception):
    """The tree with the release in it is not what it must be."""


def number(release):
    return runtime.number(release.removeprefix("v"))


def candidates(root, proposed):
    """([(release, tag)] to look at, the newest first, None), or ([], why there is none). PROPOSED: whether a pull request is open."""
    limit = runtime.hub_version(root) if runtime.switches(root)["hub"] else None
    have, runs = runtime.pinned_release(root)["relay.version"], units.published()
    if not runs:
        if have is not None or proposed:
            raise Problem(f"the registry lists no Relay release, and {f'main pins {have}' if have else 'one is proposed'}: nothing is changed")
        return [], "the registry has no Relay release with a guest artifact"
    allowed = [run for run in runs if limit is None or number(run[0]) <= limit]
    if not allowed:
        return [], "the registry has no Relay release with a guest artifact that is not newer than the hub"
    newer = [run for run in allowed if have is None or number(run[0]) > number(have)]
    return newer[:LOOK], None if newer else f"main pins relay {have}, and the newest it may pin is {allowed[0][0]}"


def run_suites(tree):
    env = {name: value for name, value in os.environ.items() if name != "FORGE_TOKEN"}
    for name in SUITES:
        done = subprocess.run([sys.executable, "-B", "-m", "unittest", f"scripts.tests.test_{name}"], cwd=tree, env=env,
                              capture_output=True, text=True, timeout=900, check=False)
        if done.returncode:
            raise Problem(f"with that release the suite test_{name} fails:\n{done.stderr[-2000:]}")


def finished_image(root, where=None, now=None):
    """The VM image that stands and is of what main pins, as the cluster reports it, or None. Main records the host release of an image
    before one is built, so without that record nobody is asked."""
    if not runtime.host_facts.committed(root)["image_release_tag"]:
        return None
    report = review.report_api.fetch_json("/v1/approvals.json", where)
    review.check_report(report, now or datetime.datetime.now(datetime.timezone.utc))
    if (report.get("image") or {}).get("state") is None:
        raise Problem("the cluster does not say what the VM image is, so whether another release needs a new one is not known")
    if review.stands(root, report):
        return None
    image = review.image_of(report)
    if image is None:
        raise Problem("the cluster reports the finished template of what main pins and does not name it, so whether it can stay is not known. "
                      "Nothing is proposed until the report has `built_image`")
    return image


def keep(tree, older, work, image):
    """Name the pair of the newer release in WORK with the VM image that stands, built from OLDER, when an agent finds the same guest in
    both. The pin goes back then: no new image is asked for. -> (what runs with it, what is said about the two), or (None, why not)."""
    newer, digest = units.pinned_artifact(tree, work), units.pinned(tree)
    if image is None or older is None:
        return None, "no finished VM image of the pinned release stands"
    if units.agent_image(work) is None:
        return None, "the release has no VM agent"
    kept, release = work.with_name("kept"), units.load(tree, units.INPUTS)[units.RELEASE_KEY]["version"]
    units.pin(tree, older)
    try:
        units.fetch(tree, kept)
        units.signature(tree, kept)
        guest = units.pinned_artifact(tree, kept)
    except units.Problem as wrong:  # not one to wait for, as an unsigned newer release is: this one is main's
        raise Problem(f"main pins the guest artifact of relay {release}, {older}, and the VM image that stands is built from it, but it cannot "
                      f"be verified again, so nothing is proposed: {wrong}") from None
    try:
        if guest.version == newer.version:
            raise units.Problem("the two are of one release")
        differs = units.one_guest(guest, newer)
    except units.Problem as why:
        units.pin(tree, digest)
        return None, str(why)
    (tree / units.PAIR).write_bytes(units.pair_text({
        "guest_release": guest.version, "guest_artifact": guest.digest, "agent_release": newer.version, "agent_commit": newer.commit,
        "agent_artifact": digest, "differs": differs}).encode("utf-8"))
    runtime.guest(tree, kept, work)
    new, why = runtime.next_release(tree, image)
    if new is None:
        raise Problem(f"the VM image that stands does not take the newer agent: {why or 'main has it'}")
    have, approved = runtime.release_of(tree), [row["name"] for row in runtime.approvals(tree)]
    review.run_from(tree, new)
    return new, (f"**Files of the guest that differ between the two releases: {differs}.**"
                 + (" The connector carries its release's version, so it differs at every release. That nothing else in it is new is a comparison "
                    "of its sources in Relay's repository, and no check here can see that." if units.CONNECTOR in differs.split(", ") else "")
                 + "\n\n" + review.what_moves(have, new, approved))


def keep_the_file(tree, left):
    """The root filesystem of the release that the pin leaves stays on the image storage: the module names it from now on. LEFT: what main has
    under `units.RELEASE_KEY`."""
    if left["rootfs"] is None:
        return
    text, digest = (tree / MODULE).read_text(encoding="utf-8"), left["rootfs"].removeprefix("sha256:")
    found = re.search(r"(?ms)^  former_rootfs = \[\n(.*?)^  \]$", text)
    if found is None:
        raise Problem(f"{MODULE} has no list `former_rootfs`, and it has to name the file of relay {left['version']}, which stays")
    if text.count("former_rootfs = [") != 1:  # the first of them could stand in a comment
        raise Problem(f"{MODULE} has `former_rootfs = [` more than once, comments included, so nothing is added to it: leave one. "
                      f"It has to name the file of relay {left['version']}, which stays")
    # In another form, a block comment for example, this could not tell an entry from a comment, or `tofu fmt` would want other spaces.
    if not all(re.fullmatch(r'    (?:"[0-9a-f]{64}",(?: # .*)?|#.*)', line) for line in found[1].splitlines()):
        raise Problem(f"{MODULE}: `former_rootfs` has a line that is neither one digest nor a `#` comment, so nothing is added to it: bring the "
                      f"list into that form. It has to name the file of relay {left['version']}, which stays")
    if f'\n    "{digest}",' not in f"\n{found[1]}":
        (tree / MODULE).write_bytes(f'{text[:found.end(1)]}    "{digest}", # {left["version"]}\n{text[found.end(1):]}'.encode("utf-8"))


def prepare(tree, release, digest, work, image=None):
    """Make the change in a checkout of main: the digest and everything that follows from it, or, when IMAGE stands and has the same guest, the
    pair. -> (paths, what is in the release, whether it has a VM agent, what runs with the pair or None, what is said about that)."""
    older, left = units.pinned(tree), yaml.safe_load((tree / units.INPUTS).read_text(encoding="utf-8"))[units.RELEASE_KEY]
    units.pin(tree, digest)
    units.fetch(tree, work)
    units.signature(tree, work)
    inside = units.pinned_artifact(tree, work).version
    if inside != release:
        raise Problem(f"a tag of relay {release} in the registry names the signed guest artifact of relay {inside}: nothing is proposed")
    units.images(tree, work)
    units.part(tree, work)
    pair, said = keep(tree, older, work, image)
    if pair is None:
        units.render(tree, work)
        runtime.guest(tree, work)
        runtime.render(tree)
        keep_the_file(tree, left)
    wrong = [*units.check(tree, work.with_name("kept") if pair else work)[0], *runtime.check(tree)[0]]
    if wrong:
        raise Problem("; ".join(wrong))
    run_suites(tree)
    paths = forge_api.git(tree, "diff", "--name-only").split()
    # What runs moves with the image: here only with the one that stands.
    strange = sorted(set(paths) - {runtime.GUEST_RELEASE, *(review.RUNS_FILES if pair else (units.INPUTS, units.JOBS, MODULE))})
    if strange:
        raise Problem(f"the release changed something else: {', '.join(strange)}")
    return paths, units.show(tree, work), runtime.pinned_release(tree)["agent_image"] is not None, pair, said


def installers_part(release):
    """What a person adds to either proposal: this repository's CI cannot read Relay's."""
    return (f"**A person adds the comparison with the installer of relay {release} before the merge**, because CI has no access to Relay's "
            f"repository: `python3 scripts/relay_agent_chart_contract.py generate --installer <checkout of relay at {release}>` "
            "(docs/runbooks/relay-agent-runtime.md, \"At each Relay release\"). `relay-agent-offline-check` is red without it once the hub has VM "
            "sites on or one of the admission rules over the VM agent refuses. Before that its log only says what to run.")


# How what a person makes gets into it.
BRANCH_OF_THEIRS = ("Do that on a branch of your own that starts from this one, and merge that one: this branch is the automation's, and its next run "
                    "makes it anew without a commit of yours. Once main has the release, the next run of the workflow relay-agent-relay-release "
                    "closes this one, or brings it to a newer signed release, or leaves it open while the signatures of a newer one are "
                    "missing. A run starts with each merge that moves the pin or the hub's image, and every hour once the hub has VM sites on. "
                    "After any other merge, start one by hand; it takes no input.")


def declines(digest):
    """The sentence by which `declined` finds the digest of a pull request. The text of a pair names the one of the older release too."""
    return f"Closing this without a merge declines `{digest}`"


def pair_body(new, digest, said):
    older, newer = new["guest_image.release"], new["relay.version"]
    return "\n".join([
        f"**Merging this is the yes to one pair: agents in VMs run with the VM agent of relay {newer}, from the VM image of relay {older} "
        "that stands.** No VM is built, and no plan waits for an approval. While the unit relay-agent-runtime is on, the installer's Job runs "
        "again and replaces the agent.", "",
        f"The two releases have the same turn driver and the same harness versions in the guest. That was compared in both guest artifacts, "
        f"whose signatures were verified. CI compares it again for every commit while main pins {older}; once the pin has moved, it holds "
        f"the pair to the values that this merge records. The VM agent, its installer and what the release says of a VM site are all of {newer}. The next release that changes the guest asks for a new VM image as always, and the pair ends with it.", "",
        f"The pair is named in `{units.PAIR}`: `guest_release: {older}` with its guest artifact `{new['guest_image.artifact']}`, and the newer "
        f"release with its own, `{digest}`.", "",
        f"{installers_part(newer)} {BRANCH_OF_THEIRS}", "",
        f"{declines(digest)}: it is not proposed again.", "", said])


def body(release, digest, shown, agent):
    return "\n".join([
        f"**Merging this has the next agent VM image built from relay {release}. It does not change what agents run from:** that is the "
        "next pull request, `relay-agent/vm-image`, once the image is there. The image itself is a build VM and a template, and "
        "their plans wait for approval like every other.", "",
        f"The decision is the one line `relay_artifact: {digest}`. The rest follows from it. "
        + ("The signatures of the guest artifact, of the VM agent, of its installer and of the Pi worker image were verified for this "
           "release and commit, with a key of docs/keys/. What the release says of a VM site was printed by its own installer." if agent else
           "**This release has no VM agent.** The signature of the guest artifact was verified for this release and commit, with a key of "
           "docs/keys/. It is good for the image and for the gates R0 and R1, and no agent can run from it."), "",
        "**`script-tests` passes only after a person has read the parity probe's three lists of targets at this release's commit** (named below; "
        "docs/runbooks/relay-agent-jobs.md, \"The network rows\"). That commit, and a list that changed, go into "
        "`scripts/tests/test_relay_agent_network_rows.py`.", "",
        *((installers_part(release), "") if agent else ()),
        BRANCH_OF_THEIRS, "",
        f"{declines(digest)}: it is not proposed again.", "",
        "## What is in the guest artifact", "", review.fence(shown), ""])


def by_the_automation(comment):
    """Whether a workflow wrote COMMENT. Anybody can write its words, and nobody else has its account."""
    user = comment.get("user") or {}
    return user.get("login") == ACTIONS_USER and user.get("id", ACTIONS_ID) == ACTIONS_ID


def closed_by_itself(forge, pull):
    """Whether the automation closed PULL. `withdraw` closes first and says so then. Words from before the closing are of another time: somebody
    opened the pull request again since, and closed it."""
    said, at = forge.call("GET", f"/issues/{int(pull['number'])}/comments"), datetime.datetime.fromisoformat
    if not isinstance(said, list):
        raise Problem(f"the forge's comments of pull request {pull['number']} are not a list")
    return any(by_the_automation(row) and (row.get("body") or "").startswith(CLOSED)
               and at(row["created_at"].replace("Z", "+00:00")) >= at(pull["closed_at"].replace("Z", "+00:00")) for row in said)


def of_the_branch(pull):
    """Whether PULL is from the BRANCH of this repository into main. A fork can have a branch of that name, and what becomes of its pull request
    is no answer. Of the open ones `open_pulls` of relay_agent_forge.py asks the same."""
    head, base = pull.get("head") or {}, pull.get("base") or {}
    return head.get("ref") == BRANCH and base.get("ref") == "main" and head.get("repo_id") == base.get("repo_id")


def declined(root, forge, digest):
    """Which pull request for DIGEST a person closed without merging it, and how to have it after all; or None. An open one for this digest is no
    answer: somebody opened it again. One for another digest says nothing of this one. Without an open one the branch is there only when a
    person closed the last one: the automation deletes the branch of what it closes."""
    now = forge.open_pulls().get(BRANCH)
    if now and declines(digest) in (now.get("body") or "") or not now and not forge_api.git(root, "ls-remote", "origin", f"refs/heads/{BRANCH}"):
        return None
    rows = forge.call("GET", "/pulls?state=closed&sort=recentupdate&limit=50&page=1")
    if not isinstance(rows, list):
        raise Problem("the forge's closed pull requests are not a list")
    for row in rows:
        if of_the_branch(row) and not row.get("merged") and declines(digest) in (row.get("body") or "") and not closed_by_itself(forge, row):
            return f"pull request {row['number']} was closed. To have it after all, " + (
                f"close pull request {now['number']} first, which is open for another digest, and open that one again" if now else
                f"open that one again or delete the branch {BRANCH}")
    return None


def propose(root, forge=None, push=None):
    """-> the line to print."""
    runs, why = candidates(root, forge is not None and BRANCH in forge.open_pulls())
    if not runs:
        if forge is not None and forge_api.withdraw(forge, root, BRANCH, f"{CLOSED}: {why}.", push):
            why += "; the open pull request was closed"
        return why
    if forge is None:
        release, tag = runs[0]
        return f"would propose relay {release}, {units.tagged(tag)}, if it is signed"
    waits, image = [], finished_image(root)
    for release, tag in runs:
        digest = units.tagged(tag)
        closed = declined(root, forge, digest)
        if closed is not None:
            return f"relay {release} is not proposed again: {closed}"
        with tempfile.TemporaryDirectory(prefix="relay-agent-release-") as tmp:
            tree, work = pathlib.Path(tmp) / "tree", pathlib.Path(tmp) / "release"
            forge_api.git(root, "worktree", "add", "--quiet", "--detach", str(tree), "HEAD")
            try:
                paths, shown, agent, pair, said = prepare(tree, release, digest, work, image)
                title = f"feat(relay-agent): build the agent VM image from relay {release}"
                if pair:
                    title = f"feat(relay-agent): agents of relay {release} run from the VM image of {pair['guest_image.release']}"
                result = forge_api.propose(forge, tree, BRANCH, title, pair_body(pair, digest, said) if pair else body(release, digest, shown, agent),
                                           paths, push, (review.HOLD,))
                why = f"; a new VM image is needed: {said}" if image and not pair else ""
                return "; ".join([f"{BRANCH}: {result} (relay {release}, {tag}{why})", *waits])
            except units.Unsigned as waiting:
                waits.append(f"{tag} waits: {waiting}")
            finally:
                forge_api.git(root, "worktree", "remove", "--force", str(tree))
    return "; ".join(waits)


def main(argv=None, stdin=None, opener=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--api")
    parser.add_argument("--repo")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.dry_run and not (args.api and args.repo):
        parser.error("--api and --repo are required without --dry-run")
    try:
        forge = None if args.dry_run else forge_api.Forge(args.api, args.repo, (stdin or sys.stdin).readline().rstrip("\r\n"), opener)
        print(f"relay_agent_relay_release: {propose(root, forge)}")
        return 0
    except (Problem, forge_api.Problem, review.Problem, *runtime.PROBLEMS, *review.NOT_KNOWN, subprocess.TimeoutExpired) as error:
        print(f"relay_agent_relay_release: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
