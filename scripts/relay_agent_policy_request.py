#!/usr/bin/env python3
"""relay_agent_policy_request.py: the policy of Relay's agents as two pull requests: the one the owner says yes to, and its signature.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-runtime.md, "Who signs the policy".

    python scripts/relay_agent_policy_request.py check [--with-the-hub] [--with-the-cluster]
        what a change brings of the policy, its signed form and the key. A FILE THAT THE CHANGE DOES NOT TOUCH IS ASKED NOTHING, compared with
        the commit of main at which the change began, and neither is one that is main's byte for byte: main's own may be newer, over or
        broken, and a change that only stops the signer passes. Each of the two policies is, byte for byte, what this tool writes. A new
        request says what kubernetes/infra/relay-agent-identity/site.yaml says, for the approved site, with dates that are still good and an
        epoch above that of main as it is now; one that repairs the form of main's alone keeps its epoch. None is taken away while main has a
        signed policy. A new signed policy says the same as the request that holds, and has not ended. In a pull request that is main's as it
        is now: scripts/relay_agent_runtime.py `check --against-main` refuses the two in one. A key is main's, or the first one.
        --with-the-hub asks the hub's own program for the pins too, which needs Docker and the hub's image. --with-the-cluster asks the
        cluster's report whether a first key is its own; without it nothing is asked over a network.
        .gitea/workflows/relay-agent-pairing-check.yaml has both
    printf '%s\\n' "$FORGE_TOKEN" | python scripts/relay_agent_policy_request.py review --api URL --repo OWNER/NAME
        proposes a new policy when the merged one does not say what is to be, and the signed one when its signature is there. Run by
        .gitea/workflows/relay-agent-pairing-review.yaml
    python scripts/relay_agent_policy_request.py review --dry-run        print what it would do; needs no token

NOBODY WRITES A POLICY BY HAND. The limits, the length of its dates and the owner's id at the hub are section `agent_policy` of site.yaml. The
site is the one in kubernetes/components/relay-vm-site-approvals/approvals.json. The pins (template, inference, runtime image, token limit) are
what `fleet-funding.js vm seed` of the hub's image prints from the site file, in a container without a network. The first policy comes in the
pull request with the approval (scripts/relay_agent_pairing.py), a later one in `relay-agent/policy-request`.

THE PROGRAM'S ANSWER COUNTS AND NOT ITS EXIT CODE: called in a way that it does not expect, it prints nothing and ends with 0. So the answer
has exactly the members of the hub's release, for exactly the site that was asked for, or there is no policy.

THE NEXT EPOCH is above every one in Git and above the last one that the signer took, which the cluster's report says: a merge that was taken
back is in Git no more, and the signer remembers it. It can also take one a moment after that answer: then the merged policy has an epoch that is
used up, and `review` proposes another one. THE REPORT IS READ ONCE in a run. Without an answer nothing is proposed that needs one, neither of
the two pull requests is closed for it, and the run fails, also when nobody needed it: the next one asks again. The same holds for the hub's
program when Docker does not start.

AN OPEN PROPOSAL KEEPS ITS DATES: the policy in it begins on the day on which it was made, and stays while another one would differ in that day
alone and its dates are good. Its checks and its approvals belong to its commit.

THE SIGNATURE COMES FROM THE CLUSTER'S REPORT and is taken for nothing: its epoch and its digest have to be those of the merged policy, and
it has to verify with the committed public half. `relay-agent/fleet-policy` then holds the merged policy and those 64 bytes. It is closed as soon
as it is for another policy than the merged one, or that one has ended, whatever the report says.

IT CANNOT MERGE. Every file it writes is on the owner-only list, and its pull requests carry the label `no-automerge`.
"""
import argparse
import datetime
import json
import pathlib
import re
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_fleet_policy as fleet  # noqa: E402
import relay_agent_forge as forge_api  # noqa: E402
import relay_agent_guest_units as guest_units  # noqa: E402
import relay_agent_pairing as pairing  # noqa: E402
import relay_agent_report as report_api  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402

SECTION = runtime.site_values.MAY_WAIT  # of site.yaml
#: The member of the policy -> the line of that section.
LIMITS = {"maxLifetimeSeconds": "max_lifetime_seconds", "turnMinutes": "turn_minutes", "maxUses": "max_uses", "maxReplacements": "max_replacements",
          "allowNewBus": "allow_new_bus", "maxBuses": "max_buses"}
PROGRAM = "dist/scripts/fleet-funding.js"
#: What `vm seed` prints for a site with a local model only.
SEED = {"tenantId", "installationId", "revision", "leaseSeconds", "maxLifetimeSeconds", "sizeProfile", "templateId", "templateDigest", "inferenceDigest",
        "runtimeDigest", "runtimeImage", "tokenLimit"}
CONNECTIONS = "kubernetes/components/relay-router-connection/connections.json"
SIGNATURE = "/v1/fleet-policy-signature.json"
REQUEST_BRANCH, SIGNED_BRANCH = "relay-agent/policy-request", "relay-agent/fleet-policy"
DATES = ("validFrom", "expiresAt", "runExpiresAt")
Problem = pairing.Problem
PROBLEMS = (*runtime.PROBLEMS, report_api.Problem, forge_api.Problem)


class NoAnswer(Problem):
    """The cluster's report does not say which epoch was taken last, or Docker did not start. It is no reason to close anything."""


# ---- the policy ------------------------------------------------------------------------------------------------------

def decided(root):
    """Section `agent_policy` of site.yaml, every value of it."""
    missing = runtime.site_values.not_said(root)
    if missing:
        raise Problem(f"{runtime.site_values.INPUTS} {SECTION}: the owner has not said {', '.join(missing)}")
    return runtime.site_values._load(root, runtime.site_values.INPUTS)[SECTION]


def vm_seed(root, tenant, installation, profile, run=subprocess.run):
    """What the hub's own program says a policy for this site has to name. It gets no network and no credential."""
    with pairing._scratch(root) as tmp:
        for name, rel in (("site.json", runtime.SITE_FILE), ("connections.json", CONNECTIONS)):
            shutil.copyfile(root / rel, pathlib.Path(tmp) / name)
        command = [*pairing.contained(), "--volume", f"{tmp}:/work:ro", "--workdir", "/app", "--env", "RELAY_VM_SITE_FILE=/work/site.json", "--env",
                   "RELAY_ROUTER_CONNECTIONS_FILE=/work/connections.json", pairing.hub(root)[0], "node", PROGRAM, "vm", "seed", tenant, installation, profile]
        try:
            done = guest_units.contained(command, 600, run)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise NoAnswer(f"the hub's program `vm seed` did not run: {type(error).__name__}") from None
    if done.returncode == 125:  # `docker run` itself: no daemon, or no image from the registry
        raise NoAnswer("the hub's program `vm seed` did not run: docker ended with 125")
    try:
        found = json.loads(done.stdout or "", object_pairs_hook=fleet._once)
    except (ValueError, fleet.Problem):
        found = None
    if done.returncode or not isinstance(found, dict) or set(found) != SEED \
            or (found["tenantId"], found["installationId"], found["sizeProfile"]) != (tenant, installation, profile):
        raise Problem(f"the hub's program `vm seed` gave no answer for this site (exit {done.returncode}, {len(done.stdout or '')} characters). It "
                      "refuses a site file without the statement about the token limit, and it is in the hub's image from Relay v0.31.0 on")
    return found


def reading(where=None):
    """What the cluster's report says of the last epoch that the signer took: 0 before the first one, else with its digest, and with the signature
    when that is made. A report that does not say it is no 0: `NoAnswer`."""
    said = "no policy is proposed while it is not known which epoch was taken last"
    try:
        report = report_api.fetch_json(SIGNATURE, where)
    except report_api.Problem as problem:
        raise NoAnswer(f"{said}: {problem}") from None
    version, epoch, digest = (report.get(name) for name in ("version", "epoch", "digest"))
    if {type(version), type(epoch)} != {int} or version != 1 or epoch < 0 \
            or epoch and not (isinstance(digest, str) and re.fullmatch(fleet.DIGEST, digest)):
        raise NoAnswer(f"{said}: {SIGNATURE} does not say it")
    return report


def answered(report):
    """REPORT, which `review` has read once and hands on, or the `NoAnswer` that it got in its place, for the one who needs an answer."""
    if isinstance(report, NoAnswer):
        raise report
    return report


def last_taken(where=None):
    return reading(where)["epoch"]


def compose(root, now, last, run=subprocess.run):
    """The policy that is to be, for the one approved site, from the start of this day on, with the next epoch. LAST is the epoch that was
    taken last (`last_taken`); a policy that is only compared, without its epoch, needs none."""
    limits, rows, whole = decided(root), runtime.approvals(root), runtime.documents(root)[2]
    if "unset" in whole:
        raise Problem("these values of the site are unset: " + ", ".join(whole["unset"]))
    if len(rows) != 1:
        raise Problem(f"{pairing.APPROVALS} approves {len(rows)} sites, and a policy is for one")
    tenant, installation = runtime.tenant(root), fleet.installation_of(rows[0]["publicKey"])
    pins = vm_seed(root, tenant, installation, whole["install"]["sizeProfile"], run)
    if pins["runtimeDigest"] != whole["site"]["release"]["runtimeDigest"]:
        raise Problem("the hub's program names another runtime than the site file")
    begins = now.astimezone(datetime.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    ends = begins + datetime.timedelta(days=limits["starts_for_days"])
    merged, signed = runtime.policy_request(root), runtime.policy_of(root)[1]
    policy = {
        "schema": fleet.SCHEMA, "epoch": max(merged["epoch"] if merged else 0, signed or 0, last) + 1, "validFrom": fleet.milliseconds(begins),
        "expiresAt": fleet.milliseconds(ends), "runExpiresAt": fleet.milliseconds(ends + datetime.timedelta(days=limits["runs_on_days"])),
        "installations": [{
            "tenantId": tenant, "installationId": installation, "ownerId": limits["owner"], "maxFleets": 1, "maxAgents": 1,
            **{member: limits[name] for member, name in LIMITS.items()}, "busIds": [],
            "templates": [{**{name: pins[name] for name in fleet.PINS}, "profile": fleet.PROFILE}]}]}
    left = fleet.problems_of_the_form(policy) + fleet.problems_of_the_dates(policy, now)
    if left:
        raise Problem("; ".join(left))
    return policy


def beside(policy, other):
    """OTHER with the epoch and the first day of POLICY: equal to POLICY when both are the same policy of another day."""
    later = policy["validFrom"] - other["validFrom"]
    return {**other, "epoch": policy["epoch"], **{name: other[name] + later for name in DATES}}


def differences(policy, wanted):
    """The members in which the two are not the same policy of another day."""
    found = [name for name in DATES if beside(policy, wanted)[name] != policy[name]]
    for path in ((), ("templates",)):
        one, other = (document["installations"][0] if not path else document["installations"][0][path[0]][0] for document in (policy, wanted))
        found += [name for name in one if name != "templates" and one[name] != other.get(name)]
    return found


def proposed(root, branch, rel=fleet.REQUEST):
    """The policy in the file REL of the open proposal of BRANCH, {} when that one is not of our form, or None without a proposal. The request
    beside a signed one says nothing of it: it is main's, and a newer one when main was taken into the branch."""
    head = forge_api.git(root, "ls-remote", "origin", f"refs/heads/{branch}").split()
    if not head:
        return None
    forge_api.git(root, "fetch", "--quiet", "--no-tags", "origin", head[0])
    try:
        found = fleet.document(forge_api.git(root, "show", f"{head[0]}:{rel}"), rel)
    except fleet.Problem:
        return {}
    found = found.get("policy") if found and rel == fleet.SIGNED else found
    return {} if fleet.problems_of_the_form(found) else found


def write(tree, now, last, branch, run=subprocess.run):
    """Write the policy that is to be into TREE, not signed: the one that the open proposal of BRANCH holds, while that is the same one of an
    earlier day and its dates are good. -> what the pull request says of it."""
    policy, before = compose(tree, now, last, run), proposed(tree, branch)
    if before and before["epoch"] == policy["epoch"] and not differences(before, policy) and not fleet.problems_of_the_dates(before, now):
        policy = before
    (tree / fleet.REQUEST).write_bytes(fleet.pretty(policy).encode("utf-8"))
    return policy, said_of(policy)


def day(value):
    return datetime.datetime.fromtimestamp(value / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def said_of(policy):
    site = policy["installations"][0]
    return "\n".join([
        f"**Merging this also says yes to the policy below, of epoch {policy['epoch']}.** The signer in the cluster then signs exactly this file, and "
        "another pull request brings its signature. Nothing starts before that one is merged.", "",
        "| The policy | |", "|---|---|",
        f"| Agents may start | from {day(policy['validFrom'])} to {day(policy['expiresAt'])} |",
        f"| The last one has ended by | {day(policy['runExpiresAt'])} |",
        "| At the same time | one fleet, with one agent |",
        f"| Starts in all | {site['maxUses']} for the whole life of the policy, replacements included. A start never comes back |",
        f"| Replacements of one agent | {site['maxReplacements']} |",
        f"| An agent lives at most | {site['maxLifetimeSeconds'] // 60} minutes, and one turn {site['turnMinutes']} |",
        f"| Buses | {'new ones are allowed, ' if site['allowNewBus'] else 'no new one, '}at most {site['maxBuses']}. It counts every bus this site ever "
        "made, those of deleted fleets too |",
        f"| Owner at the hub | `{site['ownerId']}` |",
        f"| Installation | `{site['installationId']}`, which follows from the site's key |",
        "| Token limit | none; the number in the file stands for that |", "",
        f"The limits are those of `{SECTION}` in `{runtime.site_values.INPUTS}`; the rest was printed by the hub's own program. "
        "docs/runbooks/relay-agent-runtime.md, \"Who signs the policy\"."]) + "\n"


# ---- the check of a pull request -------------------------------------------------------------------------------------

def touched(root):
    """Those of the three files that this change changes: they differ from the commit of main at which it began, and from main as it is now. When
    both have merged the same commits, each for itself, it began at several, and one of them is enough. Of the rest main may have newer
    ones, which the merge keeps."""
    found, files = set(), (fleet.REQUEST, fleet.SIGNED, fleet.PUBLIC)
    try:
        for base in forge_api.git(root, "merge-base", "--all", "HEAD", "origin/main").split():
            found.update(forge_api.git(root, "diff", "--name-only", "--no-renames", base, "--", *files).splitlines())
    except forge_api.Problem as problem:
        raise Problem(f"what is new in this change is not known: {problem}") from None
    return {rel for rel in found if not ((root / rel).is_file() and (root / rel).read_bytes() == of_main(root, rel))}


def of_main(root, rel):
    """The bytes of the file REL on main as it is now, or None when main has no such file."""
    done = subprocess.run(["git", "-C", str(root), "show", f"origin/main:{rel}"], capture_output=True, timeout=60, check=False)
    if done.returncode:
        listed = subprocess.run(["git", "-C", str(root), "ls-tree", "--name-only", "origin/main", "--", rel], capture_output=True, text=True,
                                timeout=60, check=False)
        if listed.returncode or listed.stdout.strip():
            raise Problem("origin/main cannot be read: what is new in this change is not known")
        return None
    return done.stdout


def request_of_main(root):
    """The policy that main asks for as it is now, or {}. A broken file there is none, so that a change can repair it."""
    try:
        found = fleet.document((of_main(root, fleet.REQUEST) or b"").decode("utf-8", "replace"), fleet.REQUEST) or {}
    except fleet.Problem:
        return {}
    return found if type(found.get("epoch")) is int else {}


def check_signed(root, now, whose):
    """A signed policy that main does not have. It is the request that holds after the merge, which is the one of WHOSE: of this change when it
    brings one, or of main as it is now. Main may have another one than when the change began, or none."""
    signed = fleet.ours(runtime.text_of(root, fleet.SIGNED), fleet.SIGNED)
    if signed is None:
        return [], "no policy is signed"  # whether that fits the switches: scripts/relay_agent_runtime.py
    epoch = runtime.policy_of(root)[1]  # it verifies the signature
    found, request = fleet.problems_of_the_form(signed["policy"]), request_of_main(root) if whose == "main" else runtime.policy_request(root)
    # The hub remembers no epoch. An older policy with its good signature would be taken by it again.
    if not request:
        found.append(f"{fleet.SIGNED} is new, and {whose} asks for no policy: nobody merged what it says")
    elif epoch < request["epoch"]:
        found.append(f"{fleet.SIGNED} is of epoch {epoch} and is not the file of main. While the policy of epoch {request['epoch']} waits for its "
                     "signature, that file stays as main has it: take main in. Going back is a newer request with the older content")
    elif fleet.canonical(signed["policy"]) != fleet.canonical(request):
        found.append(f"{fleet.SIGNED}, of epoch {epoch}, is another policy than the request of {whose}, of epoch {request['epoch']}")
    elif not found and fleet.ended(signed["policy"], now):
        found.append(f"{fleet.SIGNED}: the policy of epoch {epoch} has ended")
    return found, f"the signed policy of epoch {epoch} is new"


def check_key(root, with_the_cluster, where):
    key = fleet.key_of(runtime.text_of(root, fleet.PUBLIC))
    theirs = (of_main(root, fleet.PUBLIC) or fleet.NO_KEY.encode("ascii")).decode("utf-8", "replace")
    theirs = fleet.key_of(theirs, f"{fleet.PUBLIC} of main")
    if key is None:  # the way back of the merge that brought it
        return [], "no key is committed"
    if theirs is not None:
        return [f"{fleet.PUBLIC} is another key than the one of main. Another key is an act of its own, and there is none yet"], ""
    if not with_the_cluster:
        return [], "the first key; the cluster's report was not asked"
    if report_api.fetch(report_api.POLICY_KEY, where) != key.encode("ascii"):  # no answer is no yes: it raises
        return [f"{fleet.PUBLIC} is not the public half that the cluster reports"], ""
    return [], "the first key is the one that the cluster reports"


def check_request(root, with_the_hub, now, run):
    request, main = fleet.ours(runtime.text_of(root, fleet.REQUEST), fleet.REQUEST), request_of_main(root)
    if request is None:
        signed = of_main(root, fleet.SIGNED)
        if signed is not None and fleet.document(signed.decode("utf-8", "replace"), f"{fleet.SIGNED} of main") is not None:
            return [f"main has a signed policy, and its request goes back after it: first {fleet.SIGNED}, then {fleet.REQUEST} in a change of its own"], ""
        return [], "no policy is asked for"
    found = fleet.problems_of_the_form(request)
    if found:
        return found, ""
    # Main has it in a form that the signer refuses. So it is signed after this merge only, and all but its epoch is asked as of a new one.
    repaired = fleet.canonical(main) == fleet.canonical(request)
    found = fleet.problems_of_the_dates(request, now)
    limits, site = decided(root), request["installations"][0]
    found += [f"{member} is {site[member]!r}, and {name} of `{SECTION}` is {limits[name]!r}" for member, name in {"ownerId": "owner", **LIMITS}.items()
              if site[member] != limits[name]]
    highest = max(main.get("epoch", 0), runtime.policy_of(root)[1] or 0)
    if request["epoch"] <= highest and not repaired:
        found.append(f"epoch {request['epoch']} is not above {highest}: each change is a higher one, also one that goes back")
    if with_the_hub and not found:
        other = differences(request, compose(root, now, 0, run))
        if other:
            found.append(f"{', '.join(other)}: not what this tool writes for the site of this change")
    return found, f"the policy of epoch {request['epoch']} is new" + ("" if with_the_hub else "; the hub's own program was not asked")


def check(root, with_the_hub=False, with_the_cluster=False, now=None, run=subprocess.run, where=None):
    """-> (problems, what was asked), of the files that this change touches and of no other. The hub's program is asked last."""
    now, new, said = now or fleet.now(), touched(root), []
    whose = "this change" if fleet.REQUEST in new else "main"
    for rel, asked in ((fleet.SIGNED, lambda: check_signed(root, now, whose)), (fleet.PUBLIC, lambda: check_key(root, with_the_cluster, where)),
                       (fleet.REQUEST, lambda: check_request(root, with_the_hub, now, run))):
        found, line = asked() if rel in new else ([], "")
        if found:
            return found, ""
        said += [line] if line else []
    return [], "; ".join(said) or "this change brings neither a policy nor a key"


# ---- the two pull requests -------------------------------------------------------------------------------------------

def reason_for_another(root, now, wanted):
    """Why the merged policy is not enough, or None."""
    merged = runtime.policy_request(root)
    if merged is None:
        return "the approved site has no policy"
    if runtime.text_of(root, fleet.REQUEST) != fleet.pretty(merged) or fleet.problems_of_the_form(merged):
        return "the merged policy is not of the form that is signed"
    other = differences(merged, wanted)
    if other:
        return f"the merged policy has another {', '.join(other)}"
    left = fleet.problems_of_the_dates(merged, now)
    return left[0] if left else None


def used_up(root, report):
    """Why the merged policy gets no signature under its epoch, or None. A policy whose merge was taken back can be signed a moment later, and
    only the cluster's report says so."""
    merged = runtime.policy_request(root)
    if runtime.policy_of(root)[1] == merged["epoch"]:
        return None
    epoch = answered(report)["epoch"]
    if epoch > merged["epoch"] or epoch == merged["epoch"] and report["digest"] != fleet.digest(merged):
        return f"epoch {epoch} was taken by another policy, and the merged one has epoch {merged['epoch']}"
    return None


def _propose(root, forge, branch, title, change, push):
    """CHANGE writes into a tree of its own and gives (the paths, the text). The result has to be one that `check` of the site takes."""
    with pairing._scratch(root) as tmp:
        tree = pathlib.Path(tmp) / "tree"
        forge_api.git(root, "worktree", "add", "--quiet", "--detach", str(tree), "HEAD")
        try:
            paths, body = change(tree)
            left = runtime.check(tree)[0]
            if left:
                raise Problem("; ".join(left))
            return forge_api.propose(forge, tree, branch, title, body, paths, push, (pairing.HOLD,))
        finally:
            forge_api.git(root, "worktree", "remove", "--force", str(tree))


def _closed(root, forge, branch, why, push):
    if forge is not None and forge_api.withdraw(forge, root, branch, f"Closed by the automation: {why}.", push):
        return f"{branch}: closed, {why}"
    return f"{branch}: {why}"


def review_request(root, forge, report, now, run, push):
    rows, attempt = runtime.approvals(root), runtime.site_values._load(root, runtime.site_values.INPUTS)["agent_site"]["attempt"]
    approved = runtime.json_of(root, runtime.APPROVED)
    if not rows or any(approved.get(row["name"], {}).get("attempt") != attempt for row in rows):
        return _closed(root, forge, REQUEST_BRANCH, "the policy comes with the approval of the site" if not rows else "the site is to be paired anew, and "
                       "the policy comes with that approval", push)
    why = reason_for_another(root, now, compose(root, now, 0, run)) or used_up(root, report)
    if why is None:
        return _closed(root, forge, REQUEST_BRANCH, "the merged policy says what is to be", push)
    last = answered(report)["epoch"]
    if forge is None:
        return f"would open {REQUEST_BRANCH}: {why}"

    def change(tree):
        return [fleet.REQUEST], f"A newer policy for the approved site: {why}.\n\n" + write(tree, now, last, REQUEST_BRANCH, run)[1]
    return f"{REQUEST_BRANCH}: " + _propose(root, forge, REQUEST_BRANCH, "policy(site): a newer policy for Relay's agents", change, push)


def signature(root, request, report):
    """The signature of REQUEST as the cluster reports it, or None: another epoch is the last one, or this one was taken and is not signed yet."""
    if report["epoch"] != request["epoch"]:
        return None
    if report["digest"] != fleet.digest(request):
        raise Problem(f"epoch {request['epoch']} was taken by another policy than the merged one")
    if "signature" not in report:
        return None
    key, given = runtime.policy_of(root)[2], report["signature"]
    if key is None or not isinstance(given, str) or not fleet.verifies(key, fleet.message(request), given):
        raise Problem(f"the signature in the report does not verify with {fleet.PUBLIC}")
    return given


def put_signed(tree, request, given):
    """The signed policy, and with the first one the switch of the hub and the Job of run 2. -> (the paths, whether it is the first)."""
    first, texts = not runtime.switches(tree)["policy"], {fleet.SIGNED: fleet.pretty({"policy": request, "signature": given})}
    if first:
        overlay = runtime.text_of(tree, pairing.HUB_OVERLAY)
        texts[pairing.HUB_OVERLAY] = overlay + f"- ../../../components/{pathlib.PurePosixPath(fleet.COMPONENT).name}\n"
        texts[runtime.AGENT_OVERLAY] = runtime.recovery(runtime.text_of(tree, runtime.AGENT_OVERLAY), True)
    for rel, text in texts.items():
        (tree / rel).write_bytes(text.encode("utf-8"))
    paths = [*texts, *(rel for rel in runtime.render(tree) if rel not in texts)]
    if first and not (runtime.switches(tree)["policy"] and runtime.switches(tree)["recovery"]):
        raise Problem(f"{pairing.HUB_OVERLAY} or {runtime.AGENT_OVERLAY} is not of the form that this tool edits")
    return paths, first


def said_of_the_signed(request, first):
    lines = ["**MERGING THIS ROLLS THE HUB.** Tell those who work with it ten minutes before, and merge it when no agent in a VM has work to lose: a "
             "hub that is away for more than 15 minutes ends every one of them.", "",
             f"This is the policy of epoch {request['epoch']} that is merged already, with its signature. `check` compares the two and verifies the "
             f"signature with `{fleet.PUBLIC}`, so this change says nothing new. It is good until {day(request['expiresAt'])}."]
    if first:
        lines += ["", "**It also switches run 2 on, so merge it as the last thing before that run, and never earlier.** The Job that ends the VM agent's pod "
                  "once follows the agent's log for six hours from this merge on, and acts at the first line `destroy_sent`, whichever VM that is. Until "
                  "the run is over, no other VM is removed and no merge changes that Job. If the six hours pass before the run, a small pull request "
                  "switches it off and another one on again.", "",
                  "**The way back**: stop and remove the agent at the hub, then revert this merge. Before that nothing else goes back."]
    return "\n".join([*lines, "", "docs/runbooks/relay-agent-runtime.md, \"Switch 4: the policy\" and \"Run 2\"."]) + "\n"


def review_signed(root, forge, report, now, push):
    request, epoch = runtime.policy_request(root), runtime.policy_of(root)[1]
    if request is None or epoch == request["epoch"]:
        return _closed(root, forge, SIGNED_BRANCH, "no policy waits for its signature", push)
    if not fleet.problems_of_the_form(request) and fleet.ended(request, now):
        return _closed(root, forge, SIGNED_BRANCH, f"the merged policy of epoch {request['epoch']} has ended", push)
    before = forge and proposed(root, SIGNED_BRANCH, fleet.SIGNED)
    if before is not None and fleet.digest(before) != fleet.digest(request):  # that needs no report
        print(f"relay_agent_policy_request: {_closed(root, forge, SIGNED_BRANCH, 'it is for another policy than the merged one', push)}")
    given = signature(root, request, answered(report))
    if given is None:
        return f"{SIGNED_BRANCH}: the policy of epoch {request['epoch']} is not signed yet"
    if forge is None:
        return f"would open {SIGNED_BRANCH}: the signed policy of epoch {request['epoch']}"

    def change(tree):
        paths, first = put_signed(tree, request, given)
        return paths, said_of_the_signed(request, first)
    return f"{SIGNED_BRANCH}: " + _propose(root, forge, SIGNED_BRANCH, f"policy(site): the signature of the policy of epoch {request['epoch']}", change, push)


def review(root, forge, where=None, now=None, run=subprocess.run, push=None):
    """-> the lines to print. FORGE is None for a dry run. Each of the two is tried whatever the other one says."""
    if not pairing.switched_on(root):
        return ["pairing by a commit is off: nothing was read and nothing is proposed"], []
    left = runtime.check(root)[0]
    if left:
        raise Problem("main itself is not consistent: " + "; ".join(left))
    now, said, failed = now or fleet.now(), [], []
    try:
        report = reading(where)
    except NoAnswer as problem:  # said here, and raised once more for the one who needs an answer: `answered`
        report = problem
        failed.append(f"{problem}. No open request is closed for that")
    for branch, one in ((REQUEST_BRANCH, lambda: review_request(root, forge, report, now, run, push)),
                        (SIGNED_BRANCH, lambda: review_signed(root, forge, report, now, push))):
        try:
            said.append(one())
        except NoAnswer as problem:
            if problem is not report:  # Docker
                failed.append(f"{branch}: {problem}. An open request stays as it is")
        except PROBLEMS as error:
            failed.append(f"{branch}: {error}")
            if forge is not None and not isinstance(error, forge_api.NotMarked):
                failed.append(_closed(root, forge, branch, "it could not be made again", push))
    return said, failed


def main(argv=None, stdin=None, opener=None, root=ROOT, where=None, now=None, run=subprocess.run):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("check")
    one.add_argument("--with-the-hub", action="store_true")
    one.add_argument("--with-the-cluster", action="store_true")
    one = sub.add_parser("review")
    one.add_argument("--api")
    one.add_argument("--repo")
    one.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "review" and not args.dry_run and not (args.api and args.repo):
        parser.error("--api and --repo are required without --dry-run")
    try:
        if args.command == "check":
            failed, said = check(root, args.with_the_hub, args.with_the_cluster, now, run, where)
            said = [] if failed else [f"OK ({said})"]
        else:
            forge = None if args.dry_run else forge_api.Forge(args.api, args.repo, (stdin or sys.stdin).readline().rstrip("\r\n"), opener)
            said, failed = review(root, forge, where, now, run)
    except (*PROBLEMS, OSError, KeyError, TypeError) as error:
        said, failed = [], [str(error) if isinstance(error, PROBLEMS) else f"unexpected {type(error).__name__}"]
    for line in said:
        print(f"relay_agent_policy_request: {line}")
    for line in failed:
        print(f"relay_agent_policy_request: {line}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
