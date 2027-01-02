#!/usr/bin/env python3
"""relay_agent_pairing.py: the approval of a VM site as a pull request, and the check of the file that holds it.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-automation.md, "Pairing a site by a commit".

    python scripts/relay_agent_pairing.py check [--with-the-hub]
        whether kubernetes/components/relay-vm-site-approvals/approvals.json can be what the hub reads: offline, from the
        committed files. With the option, and once pairing by a commit is on, also whether the hub gets exactly that file
        from the tree that Flux builds, AS BUILT, and whether its own reader takes it, which needs Docker and the hub's image
        (.gitea/workflows/relay-agent-pairing-check.yaml)
    printf '%s\\n' "$FORGE_TOKEN" | python scripts/relay_agent_pairing.py review --api URL --repo OWNER/NAME
        proposes the entry a site asks to be approved with. Run by .gitea/workflows/relay-agent-pairing-review.yaml
    python scripts/relay_agent_pairing.py review --dry-run      print what it would do; needs no token
    python scripts/relay_agent_pairing.py approver
        THE OPERATOR'S, ONCE: reads the subject of the person who approves from the terminal, encrypts it with `sops` and writes
        approver.sops.yaml. It needs no key and calls nobody. The owner merges the file, and with it whose name an approval carries

THE SWITCH is `suspend` of kubernetes/apps/clusters/ai/relay-agent-pairing.yaml. While it is true `review` reads nothing
and proposes nothing. `check` refuses it false without the two things that belong to it: an approver and the approvals in the
hub's overlay.

THE APPROVER'S SUBJECT IS NOT PUBLISHED. An entry says {{.approver_subject}} in its place, which is a subject in the hub's form,
so that the hub's program reads the file as it is. In the cluster External Secrets puts the real one in
(kubernetes/components/relay-vm-site-approvals/approver.yaml).

WHERE AN ENTRY COMES FROM: the installer of the site made the key in the cluster, the collector publishes the entry in the
cluster's read-only report (scripts/relay_agent_report.py, over verified TLS), and THE RELAY REPOSITORY'S OWN PROGRAM writes
it into the file: `vm-site-approvals.js propose` of the hub's image, the digest that kubernetes/apps/apps/relay/relay.yaml
pins, in a container without a network. This tool then proves that the file gained that entry and nothing else, and adds the
record of what the site is at this moment (scripts/relay_agent_runtime.py, approved-input.json), and the policy for this site,
not signed yet (scripts/relay_agent_policy_request.py): one merge says yes to both, and neither is of use without the other.

MERGING IS THE APPROVAL, AND THIS TOOL CANNOT MERGE: its token opens a pull request, the file is on the list of owner-only
paths (docs/runbooks/relay-agent-automation.md, "Who may approve"), and the pull request carries the label `no-automerge` from its first moment. The hub approves in the name of the
approver, and only what the entry says, member for member.

A report that cannot be read, or is old, closes an open proposal and fails the run: nobody is asked to approve what is not
known to be asked for.
"""
import argparse
import datetime
import getpass
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_approval as approval  # noqa: E402
import relay_agent_forge as forge_api  # noqa: E402
import relay_agent_guest_units as guest_units  # noqa: E402
import relay_agent_pairing_collector as collector  # noqa: E402
import relay_agent_report as report_api  # noqa: E402

COMPONENT = "kubernetes/components/relay-vm-site-approvals"
APPROVALS = f"{COMPONENT}/approvals.json"
FILLED = f"{COMPONENT}/approver.yaml"  # what puts the approver's subject into the file on its way to the hub
MOUNT = f"{COMPONENT}/deployment.yaml"
APPROVER = f"{COMPONENT}/approver.sops.yaml"
KUSTOMIZATION = f"{COMPONENT}/kustomization.yaml"
SUBJECT_KEY = "approver_subject"
STAND_IN = "{{." + SUBJECT_KEY + "}}"  # approver.yaml: the template that External Secrets fills
SWITCH = "kubernetes/apps/clusters/ai/relay-agent-pairing.yaml"
HUB = "kubernetes/apps/apps/relay/relay.yaml"
HUB_OVERLAY = "kubernetes/apps/apps/relay/kustomization.yaml"
HUB_NAMESPACE = "relay"
HUB_BUILT = "kubernetes/apps/apps"  # what the unit `apps` builds: the hub's overlay is one resource of it (clusters/ai/apps.yaml)
FILES = (APPROVALS, FILLED, MOUNT, KUSTOMIZATION, SWITCH, HUB, HUB_OVERLAY)
KUSTOMIZE = "scripts/manifest-lint.sh"  # pins the image that builds every overlay in CI
REPORT = "/v1/site-approval-request.json"
SITE_FILE = "kubernetes/components/relay-vm-sites/site.json"  # generated (scripts/relay_agent_runtime.py)
REQUEST = "kubernetes/components/relay-fleet-policy/policy-request.json"  # the policy that comes with the approval
BRANCH = "relay-agent/site-approval"
HOLD = "no-automerge"  # the review bots' absolute hold (ansible/roles/pr_reviewer)
MAX_AGE = datetime.timedelta(minutes=30)
MAX_BYTES, MAX_APPROVALS = 256 * 1024, 256  # packages/contracts/vm-site-approvals.ts of the relay repository
PROGRAM = "dist/scripts/vm-site-approvals.js"
IMAGE = re.compile(r"registry\.chifor\.me/relay/control-plane@sha256:[0-9a-f]{64}")
# Printable, no space, no `|`, which separates the issuer, and no `"` or `\`: External Secrets writes it into a text of JSON.
SUBJECT = re.compile(r"[\x21\x23-\x5b\x5d-\x7b\x7d\x7e]{1,255}")


class Problem(Exception):
    """The tree, the report or the hub's program is not what this tool expects."""


def load(root, rel):
    try:
        return yaml.safe_load((root / rel).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise Problem(f"{rel} cannot be read: {type(error).__name__}") from None


def switched_on(root):
    value = load(root, SWITCH)["spec"].get("suspend", False)
    if type(value) is not bool:
        raise Problem(f"{SWITCH}: suspend is neither true nor false")
    return not value


def hub(root):
    """(the hub's image, its OIDC issuer), from the Deployment that pins both."""
    try:
        documents = yaml.load_all((root / HUB).read_text(encoding="utf-8"), approval.LOADER)
        (deployment,) = [d for d in documents if d and d["kind"] == "Deployment"]
        (container,) = [c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "relay"]
        (issuer,) = [e["value"] for e in container["env"] if e["name"] == "OIDC_ISSUER"]
        image = container["image"]
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        raise Problem(f"the hub's image and issuer cannot be read from {HUB}: {type(error).__name__}") from None
    if not IMAGE.fullmatch(image) or not re.fullmatch(r"https://[\x21-\x7b\x7d\x7e]+", issuer):
        raise Problem(f"{HUB}: the hub's image is not pinned by digest, or its issuer is no https address")
    return image, issuer


def approver(root):
    """How an entry names the approver: `<issuer>|` and the stand-in. None while the owner has named nobody."""
    listed = load(root, KUSTOMIZATION).get("resources")
    if not (root / APPROVER).exists() and listed == []:
        return None
    if listed != ["approver.yaml", "approver.sops.yaml"]:
        raise Problem(f"{KUSTOMIZATION} lists approver.yaml and approver.sops.yaml together, or none of them")
    if not encrypted(load(root, APPROVER)):
        raise Problem(f"{APPROVER} is not the encrypted Secret that `scripts/relay_agent_pairing.py approver` writes. A subject "
                      "in plain text there would be public")
    return f"{hub(root)[1]}|{STAND_IN}"


def encrypted(document):
    """Whether DOCUMENT is the approver's Secret as sops writes it."""
    try:
        return (document["kind"], document["metadata"]["name"], document["metadata"]["namespace"], set(document["stringData"])) == (
            "Secret", "relay-vm-site-approver", HUB_NAMESPACE, {SUBJECT_KEY}) and "mac" in document["sops"] \
            and document["stringData"][SUBJECT_KEY].startswith("ENC[AES256_GCM,")
    except (KeyError, TypeError, AttributeError):
        return False


def name_approver(root, subject, run=subprocess.run):
    """Write the approver's subject, encrypted for the cluster, and list the two files. -> the paths written."""
    if not SUBJECT.fullmatch(subject):
        raise Problem("the subject is the `sub` alone, printable, without a space, the issuer or a `|`")
    secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "relay-vm-site-approver", "namespace": HUB_NAMESPACE, "labels": {
        "app.kubernetes.io/part-of": "relay", "velero.io/exclude-from-backup": "true"}}, "stringData": {SUBJECT_KEY: subject}}
    with tempfile.TemporaryDirectory() as tmp:
        plain = pathlib.Path(tmp, "approver.yaml")
        plain.write_text(yaml.safe_dump(secret, sort_keys=False), encoding="utf-8", newline="\n")
        try:
            done = run(["sops", "--config", str(root / ".sops.yaml"), "--encrypt", "--filename-override", APPROVER, "--input-type", "yaml",
                        "--output-type", "yaml", str(plain)], cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Problem(f"sops did not run: {type(error).__name__}") from None
    try:  # all of it before the first write: what is not encrypted gets into no file of the checkout, and is not shown
        fine = done.returncode == 0 and subject not in done.stdout and encrypted(yaml.safe_load(done.stdout))
    except yaml.YAMLError:
        fine = False
    if not fine:
        raise Problem("sops did not encrypt the subject. Nothing was written")
    text = (root / KUSTOMIZATION).read_text(encoding="utf-8")
    if text.count("\nresources: []\n") == 1:
        text = text.replace("\nresources: []\n", "\nresources:\n- approver.yaml\n- approver.sops.yaml\n")
    (root / APPROVER).write_bytes(done.stdout.replace("\r\n", "\n").encode("utf-8"))
    (root / KUSTOMIZATION).write_bytes(text.encode("utf-8"))
    approver(root)
    return [APPROVER, KUSTOMIZATION]


def approvals_of(raw):
    """The entries of the file's bytes: what the hub's reader takes, as far as it can be said without it."""
    if len(raw) > MAX_BYTES:
        raise Problem(f"{APPROVALS} is longer than the hub reads")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=collector._once)
    except (collector.Refusal, ValueError) as error:
        raise Problem(f"{APPROVALS} is not JSON, or has a member twice: {error}") from None
    if not isinstance(document, dict) or set(document) != {"version", "approvals"} or document["version"] != 1 \
            or not isinstance(document["approvals"], list) or len(document["approvals"]) > MAX_APPROVALS:
        raise Problem(f"{APPROVALS} must hold exactly version: 1 and approvals, a list")
    for index, row in enumerate(document["approvals"]):
        by = row.get("approvedBy") if isinstance(row, dict) else None
        try:
            collector.entry({key: value for key, value in row.items() if key != "approvedBy"} if isinstance(row, dict) else row)
        except collector.Refusal as error:
            raise Problem(f"{APPROVALS}: entry {index + 1}: {error}") from None
        if not isinstance(by, str) or not by:
            raise Problem(f"{APPROVALS}: entry {index + 1} names no approver")
    for member in ("name", "publicKey"):
        given = [row[member] for row in document["approvals"]]
        if len(set(given)) != len(given):
            raise Problem(f"{APPROVALS}: two entries have the same {member}")
    return document["approvals"]


def problems(root):
    """Everything that is wrong with the committed files, without a network and without the hub's program."""
    found = []
    try:
        rows, by, on = approvals_of((root / APPROVALS).read_bytes()), approver(root), switched_on(root)
        hub(root)
        included = f"../../../components/{pathlib.PurePosixPath(COMPONENT).name}" in load(root, HUB_OVERLAY).get("components", [])
    except (Problem, OSError, KeyError, TypeError, AttributeError) as error:
        return [str(error) if isinstance(error, Problem) else f"unexpected {type(error).__name__}"]
    if by is None and rows:
        found.append(f"{APPROVALS} approves a site and nobody is named who may ({APPROVER})")
    for row in rows:
        if by is not None and row["approvedBy"] != by:
            found.append(f"{APPROVALS}: approvedBy of {row['name']} is not {by}: the approver is never written out here")
    if on and by is None:
        found.append(f"{SWITCH} is on and there is no approver ({APPROVER})")
    if on and not included:
        found.append(f"{SWITCH} is on and {HUB_OVERLAY} does not include {COMPONENT}: the hub would read no approval")
    return found


def contained():
    """A container that can do nothing but read, write and compute where it is told to."""
    user = f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else "1000:1000"
    return ["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt",
            "no-new-privileges", "--memory", "1g", "--pids-limit", "256", "--user", user]


def as_built(root, run=subprocess.run):
    """The hub's objects as Flux makes them: from the tree that its unit builds, not from the hub's overlay alone. So every component is
    in them, whatever its place in the list, and what the kustomization above the overlay does to them."""
    try:
        (image,) = re.findall(r'^KUSTOMIZE_IMAGE="(\S+@sha256:[0-9a-f]{64})"$', (root / KUSTOMIZE).read_text(encoding="utf-8"), re.M)
        done = guest_units.contained([*contained(), "--volume", f"{root}:/repo:ro", "--workdir", "/repo", image, "build", HUB_BUILT], 600, run)
        objects = [d for d in yaml.safe_load_all(done.stdout or "") if d]
    except (OSError, ValueError, subprocess.TimeoutExpired, yaml.YAMLError) as error:
        raise Problem(f"{HUB_BUILT} was not built: {type(error).__name__}") from None
    if done.returncode or not objects:
        raise Problem(f"{HUB_BUILT} does not build (exit {done.returncode})")
    return objects


def check_as_built(root, run=subprocess.run):
    """The hub gets the reviewed file with the approver's subject in it, that file only, and reads it. A component after ours in the
    overlay, or a patch in the kustomization above it, could put another text into the ConfigMap, fill it another way, or put another
    file before the hub, and no path of the owner's list would be touched. That no other unit brings one of these objects is asked
    where every unit is built (scripts/tests/test_relay_agent_guards.py, BuiltElsewhere)."""
    wanted = load(root, MOUNT)
    (name, namespace), pod = (wanted["metadata"][key] for key in ("name", "namespace")), wanted["spec"]["template"]["spec"]
    (container,), (volume,) = pod["containers"], pod["volumes"]
    (setting,), (mount,) = container["env"], container["volumeMounts"]
    filled = [d for d in yaml.safe_load_all((root / FILLED).read_text(encoding="utf-8")) if d] + [load(root, APPROVER)]
    (maker,) = [d for d in filled if d["kind"] == "ExternalSecret"]
    (template,) = maker["spec"]["target"]["template"]["templateFrom"]
    objects = as_built(root, run)

    def one(kind, called):
        found = [d for d in objects if d["kind"] == kind and (d["metadata"]["name"], d["metadata"].get("namespace")) == (called, namespace)]
        if len(found) != 1:
            raise Problem(f"{HUB_BUILT} makes {len(found)} {kind} {called}, not one")
        return found[0]
    given = one("ConfigMap", template["configMap"]["name"])
    if given.get("binaryData") or given.get("data") != {pathlib.PurePosixPath(APPROVALS).name: (root / APPROVALS).read_text(encoding="utf-8")}:
        raise Problem(f"the hub would get something else than {APPROVALS}: a patch, a component or a generator of {HUB_BUILT} changes "
                      "the ConfigMap")
    for d in filled:
        built = one(d["kind"], d["metadata"]["name"])
        if {key: value for key, value in built.items() if key != "metadata"} != {key: value for key, value in d.items() if key != "metadata"}:
            raise Problem(f"the approver would not be put in as {FILLED} says: a patch or a component of {HUB_BUILT} changes the "
                          f"{d['kind']} {d['metadata']['name']}")
    secret = volume["secret"]["secretName"]
    second = [f"{d['kind']} {d['metadata']['name']}" for d in objects if d["metadata"].get("namespace") == namespace
              and secret in (d["metadata"]["name"] if d["kind"] in ("Secret", "ExternalSecret") else None,
                             (d.get("spec", {}).get("target") or {}).get("name") if d["kind"] == "ExternalSecret" else None)
              and (d["kind"], d["metadata"]["name"]) != ("ExternalSecret", maker["metadata"]["name"])]
    if second:
        raise Problem(f"{HUB_BUILT} makes the Secret {secret} a second time: {', '.join(second)}")
    made, below = one("Deployment", name)["spec"]["template"]["spec"], mount["mountPath"].rstrip("/") + "/"
    reader = next((c for c in made["containers"] if c["name"] == container["name"]), {"image": None})
    if reader["image"] != hub(root)[0] or [v for v in made["volumes"] if v["name"] == volume["name"]] != [volume] \
            or [e for e in reader["env"] if e["name"] == setting["name"]] != [setting] \
            or [m for m in reader["volumeMounts"] if f"{m['mountPath'].rstrip('/')}/".startswith(below)] != [mount]:
        raise Problem(f"the hub would not read {APPROVALS} as {MOUNT} says: a patch or a component of {HUB_BUILT} changes the Deployment")


def run_program(root, directory, *args, run=subprocess.run):
    """The hub's own program on the files of DIRECTORY, as the event it prints. It gets no network and no credential."""
    image, issuer = hub(root)
    command = [*contained(), "--volume", f"{directory}:/work", "--workdir", "/app", image, "node", PROGRAM, *args, issuer]
    try:
        done = guest_units.contained(command, 600, run)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Problem(f"the hub's program did not run: {type(error).__name__}") from None
    lines = [line for line in (done.stdout or "").splitlines() if line.startswith("{")]
    try:
        said = json.loads(lines[-1])
        event = said["event"]
    except (IndexError, ValueError, KeyError, TypeError):
        raise Problem(f"the hub's image did not run {PROGRAM} (exit {done.returncode}). It is in it from the first hub release "
                      "with VM sites on, and a runner on Docker's classic image store has to log in to pull the image "
                      "(docs/runbooks/registry-cache.md, \"Pulling with Docker\")") from None
    if (done.returncode, event) not in ((0, "usable"), (0, "proposed"), (0, "unchanged"), (2, "refused")):
        raise Problem(f"the hub's program answered {event!r} with exit {done.returncode}")
    return event, said.get("reason")


def _scratch(root):
    """A directory the Docker of the runner can mount too: below the checkout, not below /tmp."""
    return tempfile.TemporaryDirectory(prefix=".relay-agent-pairing-", dir=root)


def check_with_the_hub(root, run=subprocess.run):
    with _scratch(root) as tmp:
        shutil.copyfile(root / APPROVALS, pathlib.Path(tmp) / "approvals.json")
        event, reason = run_program(root, tmp, "check", "/work/approvals.json", run=run)
    if event != "usable":
        raise Problem(f"the hub would not use {APPROVALS}: {reason}")


def requested(where=None, now=None):
    """The entry a site asks to be approved with, or None. Raises when that is not known."""
    report = report_api.fetch_json(REPORT, where)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        updated = datetime.datetime.strptime(report["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        request, refused = report["request"], report["refused"]
    except (KeyError, TypeError, ValueError):
        raise Problem("the report of the site's request is not of its form") from None
    if report.get("version") != 1 or not -datetime.timedelta(minutes=5) <= now - updated <= MAX_AGE:
        raise Problem("the report of the site's request is old: the collector does not run")
    if refused is not None:
        raise Problem("the collector refused what the site asks for; its report says why")
    try:
        return None if request is None else collector.entry(request)
    except collector.Refusal as error:
        raise Problem(f"the site's request: {error}") from None


def propose_into(tree, request, by, now=None, run=subprocess.run, where=None):
    """Let the hub's program write REQUEST into TREE's file, and prove that it did that and only that. Beside it comes the policy for that
    site. -> (the entries that it replaces, what is said of the policy)."""
    path = tree / APPROVALS
    before = approvals_of(path.read_bytes())
    with _scratch(tree) as tmp:
        work = pathlib.Path(tmp)
        shutil.copyfile(path, work / "approvals.json")
        (work / "request.json").write_text(json.dumps(request) + "\n", encoding="utf-8")
        event, reason = run_program(tree, work, "propose", "/work/approvals.json", "/work/request.json", by, run=run)
        if event != "proposed":
            raise Problem(f"the hub's program did not take the site's request: {reason or event}")
        raw = (work / "approvals.json").read_bytes()
    wanted = {**request, "approvedBy": by}
    kept = [row for row in before if row["name"] != request["name"] and row["publicKey"] != request["publicKey"]]
    after = approvals_of(raw)
    if wanted not in after or [row for row in after if row != wanted] != kept:
        raise Problem("the hub's program changed something else than the site's entry")
    path.write_bytes(raw)
    left = record(tree)[0]  # what it still waits for is the policy, which comes now
    left = problems(tree) + left
    if left:
        raise Problem("; ".join(left))
    said = policy(tree, now, run, where)
    left, late = record(tree)
    if left + late:
        raise Problem("; ".join(left + late))
    return [row for row in before if row not in kept], said


def policy(tree, now=None, run=subprocess.run, where=None):
    """Write the policy for the site that TREE approves, not signed. -> what the pull request says of it. A site without one could start
    nothing, and the one yes is for both."""
    import relay_agent_policy_request as policy_request  # it reads this module
    try:
        return policy_request.write(tree, now or datetime.datetime.now(datetime.timezone.utc), policy_request.last_taken(where), BRANCH, run)[1]
    except policy_request.PROBLEMS as error:
        raise Problem(str(error)) from None


def record(tree):
    """Write what the site is when it is approved. -> (what is wrong with the tree then, what the merge still waits for). A site that is
    paired anew on purpose has a policy for its key before. The new key is in this proposal and nowhere else, so a policy for it cannot be
    there earlier: it is the other half of the same merge, and `policy` writes it next. Any other key that does not fit is refused."""
    import relay_agent_runtime as runtime  # it reads this module
    try:
        before = runtime.json_of(tree, runtime.APPROVED)
        strange = sorted(set(runtime.render(tree)) - {runtime.APPROVED})
        late = runtime.request_of_another_site(tree)
        if late and not runtime.paired_anew(tree, before):
            late = []
        return [f"main has a stale file: {rel}" for rel in strange] or [line for line in runtime.check(tree)[0] if line not in late], late
    except runtime.PROBLEMS as error:
        return [str(error)], []


def body_of(request, by, replaced, unlimited=None, policy_says=""):
    lines = [f"**Merging this approves the VM site `{request['name']}`: the hub then admits the holder of the key below, in the "
             "name of the approver. Closing it, or leaving it open, approves nothing.**", "",
             "Compare each value with the reviewed site input. The installer made the key in the cluster and published this "
             "entry; nobody copied it.", "", "| Member | Value |", "|---|---|"]
    lines += [f"| `{member}` | `{value}` |" for member, value in {**request, "approvedBy": by}.items()]
    if unlimited:
        lines += ["", f"**The agents of this site have NO TOKEN LIMIT.** Their one model is `{unlimited['model']}`, and the site file says that "
                  "it is the estate's own. The hub sees only the word `local` that somebody gave the Router's account behind it: whoever "
                  "puts `local` on a paid account removes the limit from that money. Read the route and its account back before you merge "
                  f"(docs/runbooks/relay-agent-runtime.md, \"No token limit\"). The site may start {unlimited['startsPerDay']} agents in 24 "
                  "hours."]
    lines += ["", "`approved-input.json` records what the site is at this approval. **A change of a row there without a new key in "
              "`approvals.json` is never merged:** the hub keeps what it approved, and the installer stops at anything else."]
    if replaced:
        lines += ["", "**It takes the place of " + ", ".join(f"`{row['name']}` with key `{row['publicKey']}`" for row in replaced)
                  + ".** A site that is paired anew has another key, and the hub revokes the old installation in the same moment. "
                    "It does so only when the old site has no agent and no workspace left (docs/runbooks/relay-agent-runtime.md, "
                    "\"Pairing anew\")."]
    if policy_says:
        lines += ["", policy_says.rstrip("\n")]
    lines += ["", f"`{STAND_IN}` stands for the approver's subject, which is encrypted in `{APPROVER}` and is not published. The entry "
              "approves its site once, and only a request that equals it in every member. The file was written by "
              f"`{PROGRAM}` of the hub's own image. docs/runbooks/relay-agent-automation.md, \"Pairing a site by a commit\"."]
    return "\n".join(lines) + "\n"


def review(root, forge, where=None, now=None, run=subprocess.run, push=None):
    """-> the line to print. FORGE is None for a dry run."""
    if not switched_on(root):
        return "pairing by a commit is off: nothing was read and nothing is proposed"
    left = problems(root)
    if left:
        raise Problem("main itself is not consistent: " + "; ".join(left))
    check_as_built(root, run)
    by = approver(root)
    try:
        request = requested(where, now)
    except (Problem, report_api.Problem) as error:
        if forge is not None and forge_api.withdraw(forge, root, BRANCH, f"Closed by the automation: {error}.", push):
            print(f"relay_agent_pairing: {BRANCH}: closed")
        raise
    if request is None or {**request, "approvedBy": by} in approvals_of((root / APPROVALS).read_bytes()):
        said = "no site asks for an approval" if request is None else f"{request['name']} is in the file already"
        if forge is not None and forge_api.withdraw(forge, root, BRANCH, f"Closed by the automation: {said}.", push):
            said += f"; {BRANCH}: closed"
        return said
    if forge is None:
        return f"would open {BRANCH}: the approval of {request['name']}"
    with _scratch(root) as tmp:
        tree = pathlib.Path(tmp) / "tree"
        forge_api.git(root, "worktree", "add", "--quiet", "--detach", str(tree), "HEAD")
        try:
            replaced, said = propose_into(tree, request, by, now, run, where)
            unlimited = json.loads((root / SITE_FILE).read_bytes()).get("release", {}).get("localModel")
            result = forge_api.propose(forge, tree, BRANCH, f"approve(site): {request['name']}", body_of(request, by, replaced, unlimited, said),
                                       [APPROVALS, REQUEST, f"{COMPONENT}/approved-input.json"], push, (HOLD,))
        finally:
            forge_api.git(root, "worktree", "remove", "--force", str(tree))
    return f"{BRANCH}: {result}"


def main(argv=None, stdin=None, opener=None, root=ROOT, where=None, now=None, run=subprocess.run, ask=getpass.getpass):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check").add_argument("--with-the-hub", action="store_true")
    sub.add_parser("approver")
    one = sub.add_parser("review")
    one.add_argument("--api")
    one.add_argument("--repo")
    one.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "review" and not args.dry_run and not (args.api and args.repo):
        parser.error("--api and --repo are required without --dry-run")
    try:
        if args.command == "approver":
            for rel in name_approver(root, ask("The approver's subject at the hub's sign-in service (`sub`, not shown): ").strip(), run):
                print(f"relay_agent_pairing: wrote {rel}")
            return 0
        if args.command == "check":
            left = problems(root)
            for line in left:
                print(f"relay_agent_pairing: {line}", file=sys.stderr)
            if left:
                return 1
            if args.with_the_hub and switched_on(root):
                check_as_built(root, run)
                check_with_the_hub(root, run)
                print("relay_agent_pairing: OK (the hub gets this file from the tree that Flux builds, and its own reader takes it)")
            else:
                print("relay_agent_pairing: OK (the hub's own reader was not asked"
                      + (")" if switched_on(root) else ": pairing by a commit is off)"))
            return 0
        forge = None
        if not args.dry_run:
            forge = forge_api.Forge(args.api, args.repo, (stdin or sys.stdin).readline().rstrip("\r\n"), opener)
        print(f"relay_agent_pairing: {review(root, forge, where, now, run)}")
        return 0
    except (Problem, report_api.Problem, forge_api.Problem, OSError, KeyError, TypeError) as error:
        print(f"relay_agent_pairing: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
