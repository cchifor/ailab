#!/usr/bin/env python3
"""relay_agent_runtime.py: the input of the one VM site, for the live hub and for the VM agent, from its sources.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-runtime.md. It READS AND WRITES FILES OF THIS CHECKOUT:
no cluster, no Proxmox, no hub, no network, no credential.

    python scripts/relay_agent_runtime.py check      what CI and the offline check run: nothing is stale, and no switch is on
                                                     before what it needs. With --against-main, for a pull request, also what
                                                     only main can say: `problems_against_main`
    python scripts/relay_agent_runtime.py render     write the generated files (CI does, and prints what was stale as a patch)
    python scripts/relay_agent_runtime.py files      the paths that `render` writes; the workflow takes no other
    python scripts/relay_agent_runtime.py show       each value and where it comes from; what is still unset
    python scripts/relay_agent_runtime.py example    a complete input with test values for what is unset, for Relay's own
                                                     reader (runbook, "At each Relay release"). Never deploy it
    python scripts/relay_agent_runtime.py guest --artifact DIR [--agent DIR]    what follows from the pinned Relay release, which
                                                     relay_agent_guest_units.py `fetch`, `images` and `part` put into DIR (CI does).
                                                     It writes vm-guest-release.json and nothing else: `render` makes the rest, and a VM
                                                     site whose sources are broken holds no release of the hosts back. The second one,
                                                     which `agent` makes, belongs to a named pair
    python scripts/relay_agent_runtime.py on --policy-key FILE    THE OPERATOR'S, ONCE: the whole change "R2 on" (runbook, "The
                                                     merges of R2"), or a refusal that says what is missing
    python scripts/relay_agent_runtime.py off        THE HUB IS DOWN: every switch off in one change (runbook, "The hub is
                                                     down"). Both write files; the pull request is what does it

THE RULE IT HOLDS: a value is typed in ONE file. `sources` below names each. The half of the input that says what an agent VM is
and where it runs (`proxmox`, the size, the egress, the hub's address) is relay-site-input.json, which scripts/relay_agent_site.py
writes, from the same functions as the R1 gate's configuration: run its `render` first. Here comes what the hub, the agent and a
Relay release add to it. What this writes, and nobody edits:
    kubernetes/components/relay-vm-sites/site.json          the hub's VM site file
    kubernetes/apps/relay-agent-runtime/generated.yaml      the installer's input, the CA of OpenBao, the copy of the signed
                                                            fleet policy once there is one, and the values of the Job
    kubernetes/components/relay-fleet-policy/deployment.yaml      the line of the policy's epoch
    kubernetes/components/relay-vm-site-approvals/approved-input.json    what an approved site was approved with
    kubernetes/infra/relay-agent-identity/vm-guest-release.json   (`guest`) of the pinned release: the digest of the turn
                                                            driver in the guest, the agent's image and the installer's, and what
                                                            that installer says a VM site of its release is (`part`)

TWO RELEASES, ON PURPOSE. The PINNED one (ansible/relay-agent-vm-image-inputs.yml) is what the next VM image is built from. The
one that RUNS is vm-agent-release.yaml with vm-agent-release-part.json: the VM image and, from the same release, everything that
must fit it. It moves as one piece, by the pull request that scripts/relay_agent_plan_review.py opens when the image of the pinned release is built
(`next_release`). So a new pin changes nothing that runs, and the agent never meets a VM of another release. THE ONE EXCEPTION is a pair
that the owner said yes to by name, in vm-agent-pair.yaml: the VM image stays that of the older release, whose guest is the same for an
agent, and everything else is of the newer one (`problems_of_the_pair`). Nobody types it:
while the pin is still at the release that runs, `check` compares the two value for value, and CI asks for the signatures of the
images that run in any case (relay_agent_guest_units.py `running`).

WHILE A VALUE IS UNSET the site file and the input are {"unset": [...]}, which the hub and the installer both refuse.

THE FLEET POLICY IS MERGED FIRST AND SIGNED AFTERWARDS. The merge of policy-request.json is the owner's yes. It is taken only for the
approved site: the installation follows from the site's key (`installation_of`), so the request of another key is refused here.
policy.json is taken only with a signature that verifies, by the `openssl` program, and only when it says what was merged. Relay's
three readers verify the signature too; this one says so before a rollout of the hub.

AN APPROVAL HOLDS MORE THAN ITS ENTRY SAYS: the hub keeps the image, the runtime, the egress and the size that the site had
then, and Relay's installer stops when the input says another one. approved-input.json is the record of it, made with the
approval. `check` refuses a change of such a value, unless the same change raises `agent_site.attempt`: the site is then paired
anew, with another key. The name of the key's Secret is a digest of those values and of the number (`key_secret`). So no key is
asked for with other values than it was approved with, and a return to an earlier release is a new pairing too. The record also has the
form of the agent's pod, because the guards admit one form only (`problems_of_the_pod`).

THE SWITCHES are the hub's components, the `suspend` lines and the line of run 2 (runbook, "The switches" and "Run 2").
`problems_of_the_switches` holds their order, forward and back, so a pull request that turns one on too early, or takes away what
another needs, fails.

FAIL CLOSED: a source that is malformed is a problem; `check` exits 1, and `render` writes nothing.
"""
import argparse
import base64
import functools
import hashlib
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import urllib.parse

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_approval as approval  # noqa: E402
import relay_agent_firewall as firewall  # noqa: E402
import relay_agent_fleet_policy as fleet  # noqa: E402
import relay_agent_guards as guards  # noqa: E402
import relay_agent_guest_units as guest_units  # noqa: E402
import relay_agent_host_facts as host_facts  # noqa: E402
import relay_agent_pairing as pairing  # noqa: E402
import relay_agent_site as site_values  # noqa: E402

RELEASE = guards.RELEASE
RELEASE_PART = "kubernetes/infra/relay-agent-identity/vm-agent-release-part.json"  # of the same release, as its installer prints it
GUEST_RELEASE = "kubernetes/infra/relay-agent-identity/vm-guest-release.json"
# The release of the hub's other site, the cluster: the Router block, the host names and the model policy. Those are the estate's.
HUB_RELEASE = "kubernetes/components/relay-cluster-release/release.json"
CLUSTER = "kubernetes/apps/relay-researcher/agent/config.json"
AILAB_CA = "ansible/roles/openbao_agent/files/ailab-root-ca.crt"

SITES = "kubernetes/components/relay-vm-sites"
POLICY = fleet.COMPONENT
RUNTIME = "kubernetes/apps/relay-agent-runtime"
SITE_FILE, GENERATED = f"{SITES}/site.json", f"{RUNTIME}/generated.yaml"
POLICY_PATCH = f"{POLICY}/deployment.yaml"
REQUEST = fleet.REQUEST  # the policy as the owner merges it, which the cluster signs
ALERT = f"{SITES}/alert.yaml"
CHART = "scripts/relay-agent-chart-contract.json"  # scripts/relay_agent_chart_contract.py writes it, from a Relay checkout
APPROVED = f"{pairing.COMPONENT}/approved-input.json"
RENDERED = (SITE_FILE, GENERATED, ALERT, POLICY_PATCH, APPROVED)
GUARDS_UNIT = "kubernetes/apps/clusters/ai/relay-agent-guards.yaml"  # brings guards.AGENT_GUARDS
# The files a value is read from: the workflow that renders starts on each (test_relay_agent_ci_workflows.py).
SOURCES = (RELEASE, RELEASE_PART, GUEST_RELEASE, HUB_RELEASE, CLUSTER, AILAB_CA, site_values.RELAY_SITE, REQUEST, f"{POLICY}/policy.json", f"{POLICY}/policy-public-key.pub",
           f"{SITES}/deployment.yaml", f"{RUNTIME}/namespace.yaml", site_values.INPUTS, host_facts.FILE, guest_units.INPUTS, pairing.HUB, pairing.HUB_OVERLAY,
           pairing.APPROVALS, CHART, guest_units.PAIR, guest_units.SIGNER, GUARDS_UNIT, f"{RUNTIME}/kustomization.yaml")
AGENT_OVERLAY = SOURCES[-1]  # the line of run 2
UNIT = "kubernetes/apps/clusters/ai/relay-agent-runtime.yaml"
APPLIER_UNIT = "kubernetes/apps/clusters/ai/relay-agent-iac.yaml"
SIGNER = "kubernetes/apps/relay-agent-release/policy-signer-cronjob.yaml"  # of the policy: it runs before the site is paired
SITE_COMPONENTS = tuple(pathlib.PurePosixPath(rel).name for rel in (SITES, pairing.COMPONENT))  # the hub's side: both or none
#: The workflow that looks by itself while a switch is on. The same pull request turns both.
LOOKING = {"hub": ".gitea/workflows/relay-agent-relay-release.yaml", "pairing": ".gitea/workflows/relay-agent-pairing-review.yaml"}

HUB_NAMESPACE = "relay"
TENANT = "00000000-0000-4000-8000-000000000001"  # the hub's own, when nothing states another (Relay's server/config.ts)
BINDING_PORT, LIVENESS_PORT = 8443, 8444
# The setting that lets the VM agent vouch for its own VM. The owner approved it for one, in one file.
EXCEPTION, EXCEPTION_FILE = "RELAY_VM_AGENT_ASSERTED_BINDING", f"{SITES}/deployment.yaml"
# The hub approves a key once, so each pairing has a key of its own (`key_secret`). The Role of installer.yaml takes the name from
# generated.yaml, the guards know its form, and scripts/tests/test_relay_agent_runtime.py finds a place that does not follow.
KEY_SECRET = "relay-vm-agent-installation-key-{}"
# Each run of the installer has an input of its own, as in Relay's chart: a pod that the Job of the run before still starts reads
# what that Job was made for, or nothing. The guards know the form.
SITE_INPUT = "relay-vm-agent-site-input-{}"
REFERENCES = {
    "livenessKeySecret": "relay-vm-agent-liveness-key",
    "enrollmentTokenSecret": "relay-vm-agent-enrollment-token",
    "proxmoxTokenSecret": "relay-vm-agent-proxmox-token",
    "fleetTlsSecret": "relay-vm-agent-fleet-tls",
    "proxmoxCaConfigMap": "relay-vm-agent-proxmox-ca",
    "hubClientCaConfigMap": "relay-vm-agent-hub-client-ca",
    "fleetPolicyConfigMap": "relay-vm-agent-fleet-policy",
}
ISSUER = {"kind": "ClusterIssuer", "name": "ailab-ca"}
# Relay's words for the owner's statement `no_token_limit`. A hub refuses the whole site file for one other letter, and so does
# every hub and installer that is older than the statement (CHART says since which release they know it).
STATEMENT = "the only model is the estate's own, without a token limit"
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
DIGEST = r"[0-9a-f]{64}"
# vm-agent-release.yaml: every value of the release that runs, with its form.
RELEASE_SHAPES = {
    "relay.version": re.compile("v" + VERSION.pattern),
    "relay.commit": re.compile(r"[0-9a-f]{40}"),
    "relay.artifact": re.compile("sha256:" + DIGEST),
    "agent_image": re.compile(r"registry\.chifor\.me/relay/vm-agent@sha256:" + DIGEST),
    "installer_image": re.compile(r"registry\.chifor\.me/relay/vm-agent-install@sha256:" + DIGEST),
    "turn_driver": re.compile(DIGEST),
    "guest_image.name": re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}"),
    "guest_image.digest": re.compile(DIGEST),
    "guest_image.release": re.compile("v" + VERSION.pattern),  # what the image was built from: `relay`, or the older one of a named pair
    "guest_image.artifact": re.compile("sha256:" + DIGEST),
}
PLACEHOLDER = fleet.PLACEHOLDER
NO_IMAGE = guards.UNSET.format(guards.INSTALL_JOB)

Problem = site_values.Problem


# The signer in the cluster reads the same two, so that the two cannot differ.
canonical, installation_of = fleet.canonical, fleet.installation_of


def content_digest(domain, value):
    return hashlib.sha256((domain + "\0" + canonical(value)).encode("utf-8")).hexdigest()


def text_of(root, rel):
    try:
        text = (root / rel).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Problem(f"{rel} cannot be read: {type(error).__name__}") from None
    if "\r" in text:
        raise Problem(f"{rel} has a carriage return")
    return text


def json_of(root, rel):
    try:
        document = json.loads(text_of(root, rel))
    except ValueError:
        raise Problem(f"{rel} is not JSON") from None
    if not isinstance(document, dict):
        raise Problem(f"{rel} is not a JSON object")
    return document


# ---- the sources ------------------------------------------------------------------------------------------------

def release_of(root):
    """vm-agent-release.yaml as {dotted name: value}, each in its form, or each None."""
    document = site_values._load(root, RELEASE)
    found = {}
    for name, value in document.items():
        found.update({f"{name}.{key}": one for key, one in value.items()} if isinstance(value, dict) else {name: value})
    if set(found) != set(RELEASE_SHAPES):
        raise Problem(f"{RELEASE}: expected exactly {', '.join(RELEASE_SHAPES)}")
    if set(found.values()) == {None}:
        return found
    for name, value in found.items():
        if not (isinstance(value, str) and RELEASE_SHAPES[name].fullmatch(value)):
            raise Problem(f"{RELEASE}: {name} is not of its form. The file is one release or none; nobody edits it")
    return found


def release_text(found):
    """vm-agent-release.yaml of {dotted name: value or None}."""
    document = {}
    for name in RELEASE_SHAPES:
        one, _, key = name.partition(".")
        if key:
            document.setdefault(one, {})[key] = found[name]
        else:
            document[one] = found[name]
    return RELEASE_HEADER + yaml.safe_dump(document, sort_keys=False, width=10**9)


def part_of(root):
    """vm-agent-release-part.json: what the release that runs says of a VM site, or None while no release runs."""
    part, release = json_of(root, RELEASE_PART), release_of(root)
    if not part and release["agent_image"] is None:
        return None
    wrong = guest_units.not_of_the_release(part, release["relay.version"] or "", release["relay.commit"], release["agent_image"],
                                           release["turn_driver"])
    if wrong:
        raise Problem(f"{RELEASE_PART} is not of the release in {RELEASE}: {wrong}. The two are one piece; nobody edits them")
    return part


@functools.cache
def signed(key, message, signature):
    """Whether SIGNATURE is the owner's over MESSAGE: Ed25519, checked with the program that the hosts' releases are checked with."""
    with tempfile.TemporaryDirectory() as work:
        names = [str(pathlib.Path(work, name)) for name in ("key", "message", "signature")]
        for name, data in zip(names, (key.encode("ascii"), message, bytes.fromhex(signature))):
            pathlib.Path(name).write_bytes(data)
        try:
            done = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", names[0], "-rawin", "-in", names[1], "-sigfile", names[2]],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Problem(f"the policy's signature could not be checked: openssl did not run ({type(error).__name__})") from None
    if done.returncode and "Signature Verification Failure" not in done.stdout + done.stderr:
        raise Problem(f"the policy's signature could not be checked: openssl 3 is needed (exit {done.returncode}: {' '.join(done.stderr.split())[:200]})")
    return done.returncode == 0


def policy_of(root):
    """(the policy's file text, its epoch, the owner's public key), each None while it is a placeholder."""
    document, key = json_of(root, f"{POLICY}/policy.json"), text_of(root, f"{POLICY}/policy-public-key.pub")
    key = fleet.key_of(key)
    if set(document) == {PLACEHOLDER}:
        return None, None, key
    epoch = document.get("policy", {}).get("epoch") if isinstance(document.get("policy"), dict) else None
    if set(document) != {"policy", "signature"} or type(epoch) is not int or not 0 < epoch < 10**15:
        raise Problem(f"{POLICY}/policy.json is not a signed fleet policy")
    if key is None:
        raise Problem(f"{POLICY}: a signed policy without the key that verifies it")
    signature = document["signature"]
    if not (isinstance(signature, str) and fleet.SIGNATURE.fullmatch(signature)) or not signed(key, fleet.message(document["policy"]), signature):
        raise Problem(f"{POLICY}/policy.json: its signature over this policy does not verify with policy-public-key.pub. The hub would take it for none")
    return text_of(root, f"{POLICY}/policy.json"), epoch, key


def pinned_release(root):
    """What `guest` wrote for the pinned release, with its version and commit: every value None while none is pinned. The part is
    `pinned_part`'s. When a pair is named for it, all but the guest image is of the agent's release."""
    pinned, have, pair = site_values._load(root, guest_units.INPUTS)[guest_units.RELEASE_KEY], json_of(root, GUEST_RELEASE), guest_units.pair_of_the_pin(root)
    said = {name: pair[f"agent_{name}"] for name in ("commit", "artifact")} | {"version": pair["agent_release"]} if pair else pinned
    if set(have) != {"artifact", "turnDriver", "part", *guest_units.AGENT_IMAGES} or have["artifact"] != pinned["artifact"]:
        raise Problem(f"{GUEST_RELEASE} is not of the guest artifact {guest_units.INPUTS} pins: "
                      ".gitea/workflows/relay-agent-guest-units.yaml writes it")
    agent, installer = (have[name] and guest_units.reference(name, have[name]) for name in guest_units.AGENT_IMAGES)
    if agent is None and said["version"] and guest_units.has_agent(root, said["version"]):
        raise Problem(f"{GUEST_RELEASE} has no value of relay {said['version']}, and that release has a VM agent: the job relay-agent-site-render of "
                      "a pull request that changes the file prints the patch for it")
    wrong = None if (agent, have["part"]) == (None, None) else guest_units.not_of_the_release(
        have["part"], said["version"] or "", said["commit"], agent, have["turnDriver"])
    if wrong:
        raise Problem(f"{GUEST_RELEASE}: its part is {wrong}")
    return {"relay.version": said["version"], "relay.commit": said["commit"], "relay.artifact": said["artifact"],
            "agent_image": agent, "installer_image": installer, "turn_driver": have["turnDriver"],
            "guest_image.release": pinned["version"], "guest_image.artifact": pinned["artifact"]}


def pinned_part(root):
    return json_of(root, GUEST_RELEASE)["part"]


def problems_of_the_pair(runs, pair):
    """Why the image and the agent that run are not of releases that may run together, or nothing: of one release, or the two that a person
    said yes to in vm-agent-pair.yaml, which has the image of the older one."""
    ours = tuple(runs[name] for name in ("guest_image.release", "relay.version", "relay.commit", "relay.artifact", "guest_image.artifact"))
    if (runs["guest_image.release"], runs["guest_image.artifact"]) == (runs["relay.version"], runs["relay.artifact"]) or pair is not None \
            and ours == tuple(pair[name] for name in ("guest_release", "agent_release", "agent_commit", "agent_artifact", "guest_artifact")):
        return []
    return [f"{RELEASE}: the VM image is of relay {ours[0]} and the VM agent of {ours[1]}, and {guest_units.PAIR} names "
            + (f"{pair['guest_release']} with {pair['agent_release']}, by another digest or commit" if pair else "no pair")
            + ": agents run from an image of their own release, or from an older one that the owner said yes to by name"]


def problems_of_the_release(root):
    """What runs is what is pinned, value for value, as long as the pin has not gone on. Of an older release this checkout has nothing to
    compare with; the signatures say what it is."""
    runs, pinned, pair = release_of(root), pinned_release(root), guest_units.pair(root)
    if runs["relay.artifact"] is None:
        return []
    found = problems_of_the_pair(runs, pair)
    if found or (runs["relay.artifact"], runs["guest_image.artifact"]) != (pinned["relay.artifact"], pinned["guest_image.artifact"]):
        return found
    other = [name for name, value in pinned.items() if runs[name] != value]
    return ([f"{RELEASE}: another {', '.join(other)} than {GUEST_RELEASE} has of the same release, whose images are the signed ones"] if other else []) + (
        [f"{RELEASE_PART} is not the part that {GUEST_RELEASE} has of the same release"] if part_of(root) != pinned_part(root) else [])


def next_release(root, image):
    """(the release that should run, None), or (None, why not, or None when main has it) for a built VM image:
    {"template_name", "image_digest", "relay_commit"} as the image build publishes them."""
    if image is None:
        return None, None
    release = {**pinned_release(root), "guest_image.name": image["template_name"], "guest_image.digest": image["image_digest"]}
    if release == release_of(root) and part_of(root) == pinned_part(root):
        return None, None
    if site_values._load(root, guest_units.INPUTS)[guest_units.RELEASE_KEY]["commit"] != image["relay_commit"]:
        return None, "it was built from another Relay release than the pinned one, whose own image comes next"
    if release["agent_image"] is None:
        return None, f"relay {release['relay.version']} has no VM agent"
    wrong = [name for name, shape in RELEASE_SHAPES.items() if not shape.fullmatch(str(release[name]))]
    if wrong:
        raise Problem(f"the built VM image or the pinned release is not of its form: {', '.join(wrong)}")
    return release, None


def take_release(root, release):
    """Have the pinned release run, with the VM image of RELEASE (`next_release`): the two files that are one piece. A pair that ran before
    is over with it."""
    (root / RELEASE).write_bytes(release_text(release).encode("utf-8"))
    (root / RELEASE_PART).write_bytes(pretty(pinned_part(root)).encode("utf-8"))
    if release["guest_image.artifact"] == release["relay.artifact"] and guest_units.pair(root):
        (root / guest_units.PAIR).write_bytes(guest_units.pair_text().encode("utf-8"))
    part_of(root)


def sources(root):
    """-> ([(name, value or None, where it is recorded)]). None is "not known yet"."""
    problems = []
    inputs = site_values._inputs(root, problems)
    if problems:
        raise Problem("; ".join(problems))
    half = json.loads(text_of(root, site_values.RELAY_SITE))  # null while a source of it is open
    hub = json_of(root, HUB_RELEASE)
    release = release_of(root)
    pinned_release(root)  # it is read when the next image is built, and must be of the pinned artifact now
    policy, epoch, owner_key = policy_of(root)
    site = inputs["agent_site"]
    here = f"{site_values.INPUTS} agent_site"
    return [
        ("name", site["name"], here),
        ("slots", site["slots"], here),
        ("attempt", site["attempt"], here),
        ("run", site["run"], here),
        ("no_token_limit", site["no_token_limit"], here),
        ("starts_per_day", site["starts_per_day"], here),
        ("half", half, f"{site_values.RELAY_SITE} (scripts/relay_agent_site.py)"),
        ("proxmox_ca", host_facts.committed(root)["proxmox_ca_certificate"] or None, host_facts.FILE),
        ("control_planes", sorted(a for a, name in firewall.KUBERNETES_NODES.items() if name.startswith("talos-cp")),
         "scripts/relay_agent_firewall.py"),
        ("endpoints", {e["name"]: (e["host"], e["port"]) for e in hub["endpoints"]}, HUB_RELEASE),
        ("router", {k: v for k, v in hub["router"].items() if k != "caSha256"}, HUB_RELEASE),
        ("model_policy", hub["template"]["harness"]["modelPolicy"], HUB_RELEASE),
        ("cluster_uid", json_of(root, CLUSTER)["identity"]["clusterUid"], CLUSTER),
        ("ailab_ca", text_of(root, AILAB_CA), AILAB_CA),
        ("agent_image", release["agent_image"], RELEASE),
        ("installer_image", release["installer_image"], RELEASE),
        ("guest_name", release["guest_image.name"], RELEASE),
        ("guest_digest", release["guest_image.digest"], RELEASE),
        ("release_version", release["relay.version"], RELEASE),
        ("release_part", part_of(root), RELEASE_PART),
        ("policy_owner_key", owner_key, f"{POLICY}/policy-public-key.pub"),
        # The two that may stay unset while the site is made: the policy comes after the approval.
        ("policy", policy, f"{POLICY}/policy.json"),
        ("policy_epoch", epoch, f"{POLICY}/policy.json"),
    ]


# What a source that is wrong raises, here and in the readers of the files that others own.
PROBLEMS = (Problem, pairing.Problem, host_facts.Problem, guest_units.Problem, fleet.Problem)
LATER = ("policy", "policy_epoch")


def unset(rows):
    return [name for name, value, _ in rows if value is None and name not in LATER]


# ---- the documents ----------------------------------------------------------------------------------------------

def edge(v):
    """The one address of the estate that an agent VM reaches: the edge, with the hub and the Router behind it."""
    found = {pin["address"] for pin in v["half"]["site"]["egress"]["pins"]}
    if len(found) != 1:
        raise Problem(f"{site_values.RELAY_SITE}: an agent VM reaches {len(found)} addresses of the estate, expected 1")
    return found.pop()


def local_model(v):
    """The owner's statement in Relay's form, or nothing. The model is the one the site's Router block names."""
    if not v["no_token_limit"]:
        return {}
    model, router = v["model_policy"], v["router"]
    if (router["routes"], router["access"], router["selection"]) != ([model], ["local"], {"kind": "model", "model": model}) \
            or "managedRoutes" in v["release_part"]:
        raise Problem(f"{site_values.INPUTS} says `no_token_limit`, and the Router block of {HUB_RELEASE} is not exactly one local "
                      "route, named as the model: a hub refuses such a site file")
    return {"localModel": {"statement": STATEMENT, "model": model, "startsPerDay": v["starts_per_day"]}}


def site_file(v):
    """What the hub reads (Relay's VmSiteProfile): what the release says (`release_part`), and what only the site can say.

    The runtime manifest in the part is that of the release's Pi worker image, a container: the budget authority knows the harness
    by it. WHAT RUNS IN THE GUEST is pinned by `guestImage.digest` and `turnDriver.digest`."""
    half, part = v["half"]["site"], v["release_part"]
    return {
        **half,
        "release": {
            **half["release"],
            **part,
            "guestImage": {"ref": v["guest_name"], "digest": v["guest_digest"]},
            "images": {"runtime": v["guest_name"]},
            # A guest reaches both at the edge, whose certificates are publicly trusted: no hubCaPem.
            "endpoints": [{"name": name, "host": host, "port": port, "pinnedAddresses": [edge(v)]}
                          for name, (host, port) in sorted(v["endpoints"].items())],
            "template": {**part["template"], "harness": {**part["template"]["harness"], "modelPolicy": v["model_policy"]}},
            # No `caSha256`: the guest checks the Router with the public roots, and the CA file of its image is the hub's. As a pin it would
            # be refused, because it holds more than 64 certificates, and comments.
            "router": v["router"],
            **local_model(v),
        },
    }


def site_input(v):
    """The installer's reviewed input (Relay's docs/runbooks/vm-agent.md, "The site input file"). Members that Relay derives
    are not in it, and `recoveryGeneration` is null: relay_agent_runtime_input.py reads it from the hub in the cluster."""
    half, proxmox = v["half"], v["half"]["proxmox"]
    namespace = half["namespace"]
    listener = f"https://relay-vm-agent.{namespace}.svc.cluster.local"
    # What the operator states about the site, for the hub and the agent to compare with each other. Relay gives the two
    # digests no other meaning, so they are taken over what makes this site this site: they change only with another one.
    facts = {"name": v["name"], "substrate": "proxmox", "clusterUid": v["cluster_uid"], "namespace": namespace,
             "nodes": sorted(proxmox["scope"]["nodes"]), "pool": proxmox["scope"]["pool"]}
    # Relay's schema asks for a key of an issuer that a VM site does not have: the agent signs with the installation key. So
    # this is no key at all, and nobody can hold its private half.
    no_key = base64.urlsafe_b64encode(hashlib.sha256(("ailab/vm-site/no-issuer-key\0" + canonical(facts)).encode()).digest())
    whole = {
        **half,
        "kubernetes": {"origin": "https://kubernetes.default.svc"},
        "identity": {"clusterUid": v["cluster_uid"]},
        "references": {"installationKeySecret": None, **REFERENCES},
        "site": site_file(v),
        "fleetBinding": {
            "signer": "installation-key",
            "origin": f"{listener}:{BINDING_PORT}",
            "livenessOrigin": f"{listener}:{LIVENESS_PORT}",
            "siteDigest": content_digest("ailab/vm-site/site", facts),
            "issuer": {
                "version": 1,
                "kind": "vm",
                "recoveryGeneration": None,
                "bindingDigest": content_digest("ailab/vm-site/binding", facts),
                "stopEpoch": 1,
                "issuerPublicKey": no_key.decode().rstrip("="),
            },
            "readiness": {"policyOwnerPublicKeyPem": v["policy_owner_key"]},
            "certificateIssuer": dict(ISSUER),
            "hubClientCertificate": {"namespace": HUB_NAMESPACE, "objectName": v["binding_object"], "issuer": dict(ISSUER)},
        },
        "network": {
            "hubIngress": {"namespace": HUB_NAMESPACE, "podLabels": dict(v["hub_labels"])},
            "hub": {"cidrs": [f"{edge(v)}/32"]},
            "proxmox": {"cidrs": [f"{urllib.parse.urlsplit(proxmox['origin']).hostname}/32"]},
            "kubernetesApi": {"cidrs": [f"{address}/32" for address in v["control_planes"]], "ports": [6443]},
            "dns": {"namespace": "kube-system", "podLabels": {"k8s-app": "kube-dns"}},
        },
        "install": {
            "name": v["name"],
            "slots": v["slots"],
            "sizeProfile": half["site"]["release"]["sizeProfiles"][0]["profile"],
            "substrate": "proxmox",
            "enrolment": ["delivered-secret"],
            "providerSlots": [f"slot-{index:02d}" for index in range(1, v["slots"] + 1)],
            "attempt": v["attempt"],
            "hubObjects": "apply",
            "trust": {"proxmoxCaPem": v["proxmox_ca"], "hubClientCaPem": v["ailab_ca"]},
        },
    }
    whole["references"]["installationKeySecret"] = key_secret(whole)
    return whole


def manifests(root):
    """What the hand-written manifests own and the input repeats: the agent's namespace, the hub's labels, the binding object."""
    def one(rel, kind, name=None):
        found = [d for d in yaml.load_all(text_of(root, rel), approval.LOADER) if d and d["kind"] == kind
                 and name in (None, d["metadata"]["name"])]
        if len(found) != 1:
            raise Problem(f"{rel} has {len(found)} objects {kind} {name or ''}")
        return found[0]

    patch = one(f"{SITES}/deployment.yaml", "Deployment")["spec"]["template"]["spec"]
    (pin,) = [volume for volume in patch["volumes"] if volume["name"] == "fleet-binding-pin"]
    hub = one(pairing.HUB, "Deployment", "relay")
    return {"agent_namespace": one(f"{RUNTIME}/namespace.yaml", "Namespace")["metadata"]["name"],
            "binding_object": pin["configMap"]["name"],
            "hub_labels": hub["spec"]["template"]["metadata"]["labels"],
            "hub_release": hub["spec"]["template"]["metadata"]["annotations"].get("chifor.me/release", "")}


def documents(root):
    """-> (the rows of `sources`, the site file, the site input). Both are {"unset": [...]} while a value is."""
    rows = sources(root)
    v = {**{name: value for name, value, _ in rows}, **manifests(root)}
    if v["half"] is not None and v["half"]["namespace"] != v["agent_namespace"]:
        raise Problem(f"{RUNTIME}/namespace.yaml and {site_values.RELAY_SITE} name two namespaces")
    if v["half"] is not None and v["half"]["hub"]["origin"] != "https://" + v["endpoints"]["hub"][0]:
        raise Problem(f"{HUB_RELEASE} and {site_values.RELAY_SITE} name two hubs")
    missing = unset(rows)
    if missing:
        return rows, {"unset": missing}, {"unset": missing}
    whole = site_input(v)
    return rows, whole["site"], whole


def approved_values(whole):
    """What the hub keeps of the input when it approves the site (Relay's docs/runbooks/vm-agent.md, "Pair a site anew")."""
    site, release = whole["site"], whole["site"]["release"]
    return {"clusterUid": whole["identity"]["clusterUid"], "enrolment": site["enrolment"], "runtimeDigest": release["runtimeDigest"],
            "guestImage": release["guestImage"], "egressDigest": site["egress"]["digest"], "sizeProfiles": release["sizeProfiles"],
            "workspace": site["workspace"], "slots": whole["install"]["slots"],
            # Not compared by the installer: a paired site just goes on without what changed here. So it is a new pairing too.
            "localModel": release.get("localModel")}


def key_secret(whole):
    """The Secret of the site's key: another one for each pairing, and the same one until then."""
    said = canonical({**approved_values(whole), "attempt": whole["install"]["attempt"]})
    return KEY_SECRET.format(hashlib.sha256(said.encode("utf-8")).hexdigest()[:12])


def approvals(root):
    return pairing.approvals_of(text_of(root, pairing.APPROVALS).encode("utf-8"))


def tenant(root):
    """The hub's tenant: what its Deployment says, or Relay's default."""
    (hub,) = [d for d in yaml.load_all(text_of(root, pairing.HUB), approval.LOADER)
              if d and (d["kind"], d["metadata"]["name"]) == ("Deployment", "relay")]
    (container,) = [c for c in hub["spec"]["template"]["spec"]["containers"] if c["name"] == "relay"]
    return next((row["value"] for row in container["env"] if row["name"] == "RELAY_TENANT_ID"), TENANT)


def policy_request(root):
    """The policy that the owner merged and the cluster signs, or None while it is the placeholder. Here it is read as JSON: nobody here knows which
    file a change brings, and one that main has keeps no change from its merge, above all not the one that stops the signer. That it is, byte for
    byte, what the tool writes, is asked where it comes in (scripts/relay_agent_policy_request.py, `check`) and where it is signed."""
    document = json_of(root, REQUEST)
    if set(document) == {PLACEHOLDER}:
        return None
    if document.get("schema") != fleet.SCHEMA or type(document.get("epoch")) is not int or not 0 < document["epoch"] < 10**15:
        raise Problem(f"{REQUEST} is not a fleet policy")
    return document


def named_by(request):
    """[(tenant, installation)] that a merged request names, or None when its list is not of its form."""
    rows = request.get("installations")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    return [(row.get("tenantId"), row.get("installationId")) for row in rows]


def request_of_another_site(root):
    """[what is wrong] when the merged request names another installation than the key in the approval makes, else []."""
    request, rows = policy_request(root), approvals(root)
    wanted = [(tenant(root), installation_of(row["publicKey"])) for row in rows]
    if request is None or not rows or named_by(request) == wanted:
        return []
    return [f"{REQUEST} is not for the site that {pairing.APPROVALS} approves: with the key in that entry the one installation is "
            f"{', '.join(installation for _, installation in wanted)}, of tenant {tenant(root)}"]


def paired_anew(root, before):
    """Whether a key may be proposed that the merged request is not for. BEFORE is main's record of its approval. The site is paired anew on
    purpose then: its `attempt` is higher than the approved one, and the request is for that approval. Without an approval on main every key is a
    first one, and the request of an earlier one stays there for its epoch (docs/runbooks/relay-agent-runtime.md, "Going back")."""
    named, now = named_by(policy_request(root)) or [], json_of(root, APPROVED)
    if not before:
        return [(of, type(installation)) for of, installation in named] == [(tenant(root), str)]
    return named == [(tenant(root), installation_of(row["publicKey"])) for row in before.values()] \
        and all(name in before and row["attempt"] > before[name]["attempt"] for name, row in now.items())


def problems_of_the_policy(root):
    """The merge of the request is the owner's yes. So it is for the approved site and for nothing else, and what says which site that is,
    is the key in its approval: the two can be one change, and a pair that does not fit is none. And what is signed is what was merged."""
    request, signed_one, found = policy_request(root), json_of(root, f"{POLICY}/policy.json"), request_of_another_site(root)
    signed_one = None if set(signed_one) == {PLACEHOLDER} else signed_one["policy"]
    if signed_one is not None and request is None:
        found.append(f"{POLICY}/policy.json is signed and {REQUEST} is the placeholder: nobody merged what it says")
    elif signed_one is not None and (signed_one["epoch"] > request["epoch"]
                                     or signed_one["epoch"] == request["epoch"] and canonical(signed_one) != canonical(request)):
        found.append(f"{POLICY}/policy.json, of epoch {signed_one['epoch']}, is not the policy that was merged as {REQUEST}, of epoch "
                     f"{request['epoch']}")
    # Of an older one only the form can be asked here. Whether it is main's: scripts/relay_agent_policy_request.py, `check`.
    return found + [f"{POLICY}/policy.json: {line}" for line in (fleet.problems_of_the_form(signed_one) if signed_one is not None else ())]


def entry_of(whole):
    """What the installer writes of the site into the entry that asks for its approval, but for the key."""
    install = whole["install"]
    return {"name": install["name"], "clusterUid": whole["identity"]["clusterUid"], **{key: install[key] for key in ("substrate", "slots", "sizeProfile")}}


def agent_pod():
    """The form of the agent's pod that the guards of this commit admit (kubernetes/apps/relay-agent-guards/vm-agent.yaml)."""
    return {part: guards.AGENT[part] for part in ("container", "args", "mounts", "volumes")}


def approved_input(root, whole, attempt, have=None):
    """{site: {publicKey, attempt, values, pod}} for each entry of approvals.json. A row stays as long as its entry has the same
    key, whatever the input says since: it is the record of what was approved. A new entry gets the values of now, so it has to be of the
    site of now: the installer may have made it from an older input, and the ConfigMap it comes from can be written. HAVE is the record to
    start from, when it is not this tree's: main's says which entries are new to main."""
    have = json_of(root, APPROVED) if have is None else have
    for row in have.values():
        if not isinstance(row, dict) or set(row) != {"publicKey", "attempt", "values", "pod"} or type(row["attempt"]) is not int:
            raise Problem(f"{APPROVED} is not of its form")
    values = None if "unset" in whole else approved_values(whole)
    kept = {name: row for name, row in have.items() if row["publicKey"] in [one["publicKey"] for one in approvals(root) if one["name"] == name]}
    for row in approvals(root):
        other = [] if row["name"] in kept or values is None else [key for key, value in entry_of(whole).items() if row[key] != value]
        if other:
            raise Problem(f"{pairing.APPROVALS}: the new entry {row['name']} has another {', '.join(other)} than the site of now: it is not its "
                          "installer's, or it is an old one's. It is not recorded")
    new = {"attempt": attempt, "values": values, "pod": agent_pod()}
    return {row["name"]: kept.get(row["name"], {"publicKey": row["publicKey"], **new}) for row in approvals(root)}


def example_part(root, agent_image, version, commit, driver):
    """A release part of the right form, made of the cluster site's release: a manifest that Relay's reader takes."""
    hub = json_of(root, HUB_RELEASE)
    template = hub["template"]
    return {"version": 1, "kind": "vm", "hubRelease": version.removeprefix("v"), "minAgent": "0.1.0",
            "agentImage": {"ref": agent_image, "release": {"version": version, "commit": commit}},
            "runtimeDigest": hub["runtimeDigest"], "runtime": {"manifest": hub["runtime"]["manifest"]},
            "turnDriver": {"contract": "relay.turn-driver/v1", "digest": driver},
            "template": {"instructionsDigest": template["instructionsDigest"],
                         "harness": {key: value for key, value in template["harness"].items() if key != "modelPolicy"}}}


def example(root):
    """A whole input. Every unset value is a test value of the right form."""
    rows = sources(root)
    ca, agent = text_of(root, AILAB_CA), "registry.chifor.me/relay/vm-agent@sha256:" + "a" * 64
    tests = {
        "proxmox_ca": ca,
        "agent_image": agent,
        "installer_image": "registry.chifor.me/relay/vm-agent-install@sha256:" + "b" * 64,
        "guest_name": "relay-agent-vm-000000000000",
        "guest_digest": "c" * 64,
        "release_version": "v0.0.0",
        "release_part": example_part(root, agent, "v0.0.0", "d" * 40, "e" * 64),
        # The public key of RFC 8032, test 1. Its private half is printed in the RFC.
        "policy_owner_key": "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA11qYAYKxCrfVS/7TyWQHOg7hcvPapiMlrwIaaPcHURo=\n"
                            "-----END PUBLIC KEY-----\n",
    }
    v = {name: tests.get(name) if value is None else value for name, value, _ in rows}
    # With the statement, said or not: Relay's installer reads this input at each release (scripts/relay_agent_chart_contract.py).
    return site_input({**v, **manifests(root), "no_token_limit": True})


# ---- the generated files ----------------------------------------------------------------------------------------

HEADER = """\
# GENERATED by scripts/relay_agent_runtime.py. DO NOT EDIT: change the source a value names (`show` lists them) and run
# `render`. CI fails on a stale file and prints the patch for it (.gitea/workflows/relay-agent-site-render.yaml).
"""
RELEASE_HEADER = """\
# GENERATED by scripts/relay_agent_runtime.py: DO NOT EDIT. THE RELAY RELEASE THAT RUNS for agents in VMs, as one piece: the VM
# image they are cloned from, and of the same release the VM agent, its installer and the turn driver in the guest
# (docs/runbooks/relay-agent-runtime.md, "Inputs"). Digests and names, no secret.
#
# The pull request relay-agent/vm-image changes it: scripts/relay_agent_plan_review.py opens it when the cluster has built the
# image of the release that ansible/relay-agent-vm-image-inputs.yml pins. Merging it is the decision that agents run from that
# image. While every value is null, nothing is decided, and the hub and the installer both refuse the site's input.
# `guest_image.release` is what the image was built from: the same release, or the older one that vm-agent-pair.yaml names with it.
"""
VALUES_NOTE = """\
# The values of the installer's Job, copied into it by kustomization.yaml. NEVER APPLIED TO THE CLUSTER
# (config.kubernetes.io/local-config). `run` changes with the image, the policy's epoch, the input and `agent_site.run`:
# another value makes the Job another Job, and Flux replaces it.
"""
INPUT_NOTE = """\
# The reviewed input of the VM site: ids, digests, public keys, addresses and names of Secrets. No secret. The hub reads its
# member `site` (kubernetes/components/relay-vm-sites/site.json). {"unset": [...]} is an input the installer refuses.
"""
CA_NOTE = "# The CA that signed OpenBao's server certificate. Public.\n"
POLICY_NOTE = """\
# The owner-signed fleet policy, byte for byte the file the hub mounts (kubernetes/components/relay-fleet-policy/policy.json).
"""


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(str, lambda dumper, value: dumper.represent_scalar(
    "tag:yaml.org,2002:str", value, style="|" if "\n" in value else '"' if value == "" else None))


def config_map(namespace, name, data, annotations=None):
    metadata = {"name": name}
    if namespace:
        metadata["namespace"] = namespace
    if annotations:
        metadata["annotations"] = annotations
    metadata["labels"] = {"app.kubernetes.io/part-of": "relay"}
    return yaml.dump({"apiVersion": "v1", "kind": "ConfigMap", "metadata": metadata, "data": data}, Dumper=_Dumper,
                     sort_keys=False, width=10**9, allow_unicode=True)


def pretty(document):
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def with_epoch(text, epoch):
    pattern = re.compile(r'(?m)^(        - name: RELAY_FLEET_POLICY_EPOCH\n          value: )"[^"\n]*"$')
    if len(pattern.findall(text)) != 1:
        raise Problem(f"{POLICY_PATCH}: expected exactly one line RELAY_FLEET_POLICY_EPOCH with its value")
    return pattern.sub(lambda match: f'{match.group(1)}"{epoch}"', text)


# The accounts and routes of the Router are its own state and in no repository, so nothing here can look behind the word `local`
# before a merge. This looks after it. `lan-<address>-<port>` is the id of an account for a server on the LAN.
ALERT_TEXT = """\
# What the statement `no_token_limit` cannot see (docs/runbooks/relay-agent-runtime.md, "No token limit"): the one route of the
# site's agents was answered by something else than a model server on the LAN. The first line finds a request on a counter that is
# there; the second finds the first request ever, which `increase` does not count.
apiVersion: monitoring.coreos.com/v1
kind: PrometheusRule
metadata:
  name: relay-vm-local-model
  namespace: relay
  labels:
    release: kube-prometheus-stack
spec:
  groups:
  - name: relay-vm-local-model
    rules:
    - alert: RelayVmModelNotLocal
      expr: |-
        (sum by (route, account, provider) (increase({series}[10m])) > 0)
        or (sum by (route, account, provider) ({series}) > 0 unless sum by (route, account, provider) ({series} offset 10m))
      labels:
        severity: critical
      annotations:
        summary: "Agents without a token limit reached {{{{ $labels.account }}}} ({{{{ $labels.provider }}}})"
        description: >-
          The route {{{{ $labels.route }}}} was answered by the Router's account {{{{ $labels.account }}}}, which is no model server on the
          LAN. The agents of the VM site have no token limit, because that route is said to be local. Take the target out of the
          route in the Router first. Then find who gave the account the class `local`. docs/runbooks/relay-agent-runtime.md, "No token limit".
"""


def alert_text(route):
    series = f'llm_router_requests_total{{job="llm-router",route="{route}",account!="",account!~"lan-[0-9.]+-[0-9]+"}}'
    return HEADER + ALERT_TEXT.format(series=series)


def rendered(root):
    """{path: text} of every generated file, and the rows of `sources`."""
    rows, for_hub, for_installer = documents(root)
    v = {name: value for name, value, _ in rows}
    namespace = manifests(root)["agent_namespace"]
    text = pretty(for_installer)
    # A release may run before the last value of a person is there. The Job has no image then: it could only refuse the input.
    image = NO_IMAGE if "unset" in for_installer else v["installer_image"]
    epoch = "" if v["policy_epoch"] is None else str(v["policy_epoch"])
    run = hashlib.sha256("\n".join((image, epoch, str(v["run"]), text)).encode("utf-8")).hexdigest()[:12]
    key = KEY_SECRET.format("unset") if "unset" in for_installer else for_installer["references"]["installationKeySecret"]
    values = {"installer_image": image, "installation_key": key, "policy_epoch": epoch, "run": run, "site_input": SITE_INPUT.format(run)}
    parts = [
        VALUES_NOTE + config_map(None, "relay-agent-runtime-values", values, {"config.kubernetes.io/local-config": "true"}),
        INPUT_NOTE + config_map(namespace, values["site_input"], {"site.json": text}),
        CA_NOTE + config_map(namespace, "relay-vm-agent-openbao-ca", {"ca.crt": v["ailab_ca"]}),
    ]
    if v["policy"] is not None:
        parts.append(POLICY_NOTE + config_map(namespace, REFERENCES["fleetPolicyConfigMap"], {"policy.json": v["policy"]}))
    return {
        SITE_FILE: pretty(for_hub),
        GENERATED: HEADER + "---\n".join(parts),
        ALERT: alert_text(v["model_policy"]),
        POLICY_PATCH: with_epoch(text_of(root, POLICY_PATCH), epoch or "unset"),
        APPROVED: pretty(approved_input(root, for_installer, v["attempt"])),
    }, rows


def render(root):
    """Write every generated file that is not current. -> the paths written."""
    stale = [(rel, text) for rel, text in rendered(root)[0].items() if not (root / rel).is_file() or text_of(root, rel) != text]
    for rel, text in stale:
        (root / rel).write_bytes(text.encode("utf-8"))
    return [rel for rel, _ in stale]


def guest_text(artifact=None, images=None, part=None, newer=None, named=None):
    """vm-guest-release.json for a checked guest artifact, the digests that `images` found and what `part` wrote, or for no release. NEWER is
    the artifact of the agent's release when a pair is named: the images and the part are of that one, and its guest must be the same for an
    agent, but for the files that the pair NAMED."""
    if artifact is None:
        return pretty({"artifact": None, "turnDriver": None, **dict.fromkeys(guest_units.AGENT_IMAGES), "part": None})
    if not isinstance(images, dict) or set(images) != set(guest_units.AGENT_IMAGES):
        raise Problem(f"{guest_units.IMAGES} is not what relay_agent_guest_units.py `images` writes")
    agent, of = images[guest_units.AGENT_IMAGES[0]], newer or artifact
    if newer is not None:
        differs = guest_units.one_guest(artifact, newer)
        if differs != named:
            raise Problem(f"{guest_units.PAIR} says that these files of the guest differ: {named}. In the two artifacts it is: {differs}")
        if agent is None:
            raise Problem(f"relay {newer.version} has no VM agent, and {guest_units.PAIR} names it for one")
    driver = agent and guest_units.turn_driver(artifact)  # of a release without a VM agent nothing runs at the site
    wrong = None if (agent, part) == (None, None) else guest_units.not_of_the_release(
        part, of.version, of.commit, agent and guest_units.reference(guest_units.AGENT_IMAGES[0], agent), driver)
    if wrong:
        raise Problem(f"{guest_units.PART} is {wrong}")
    return pretty({"artifact": artifact.digest, "turnDriver": driver,
                   **{name: images[name] for name in guest_units.AGENT_IMAGES}, "part": part})


def guest(root, directory, newer=None):
    """Write vm-guest-release.json for the pinned release, or for the pair that is named for it."""
    if (root / GUEST_RELEASE).is_symlink():
        raise Problem(f"{GUEST_RELEASE} is a link: git then compares where it points to, and not what is written there")
    pair = guest_units.pair_of_the_pin(root)
    if guest_units.pinned(root) is None:
        text = guest_text()
    elif directory is None:
        raise Problem("guest needs --artifact, the pinned artifact as relay_agent_guest_units.py `fetch` made it")
    elif (pair is None) != (newer is None):
        raise Problem(f"{guest_units.PAIR} names {'no' if pair is None else 'a'} pair for the pinned release: guest needs --agent, what "
                      "relay_agent_guest_units.py `agent` made, exactly while it names one")
    else:
        where = pathlib.Path(newer or directory)
        text = guest_text(guest_units.pinned_artifact(root, directory), json_of(where, guest_units.IMAGES), json.loads(text_of(where, guest_units.PART)),
                          pair and guest_units.pinned_artifact(root, newer, pair["agent_artifact"]), pair and pair["differs"])
    (root / GUEST_RELEASE).write_bytes(text.encode("utf-8"))


# ---- the switches -----------------------------------------------------------------------------------------------

def included(root):
    """The names of the hub's components."""
    return {pathlib.PurePosixPath(row).name for row in site_values._load(root, pairing.HUB_OVERLAY).get("components", [])}


def is_on(root, unit):
    value = site_values._load(root, unit)["spec"].get("suspend", False)
    if type(value) is not bool:
        raise Problem(f"{unit}: suspend is neither true nor false")
    return not value


def switches(root):
    have = included(root)
    return {
        "hub": "relay-vm-sites" in have,
        "approvals": "relay-vm-site-approvals" in have,
        "agent": is_on(root, UNIT),
        "pairing": is_on(root, pairing.SWITCH),
        "policy": "relay-fleet-policy" in have,
        "recovery": bool(site_values._load(root, AGENT_OVERLAY).get("components")),
    }


def number(version):
    match = VERSION.fullmatch(version)
    return tuple(int(part) for part in match.groups()) if match else None


def hub_version(root):
    """The release of the live hub as three numbers, or None."""
    release = re.match(r"relay-([0-9.]+)-", manifests(root)["hub_release"])
    return number(release.group(1)) if release else None


def problems_of_the_approval(root):
    """A change of what the hub keeps of an approved site: the installer would stop at it (`binding_mismatch`)."""
    rows, _, whole = documents(root)
    attempt, found = {name: value for name, value, _ in rows}["attempt"], []
    for name, row in approved_input(root, whole, attempt).items():
        now = None if "unset" in whole else approved_values(whole)
        other = [key for key in now or {} if (row["values"] or {}).get(key) != now[key]]
        if attempt < row["attempt"]:
            found.append(f"{site_values.INPUTS} agent_site.attempt is {attempt}, and {name} is approved with the key of {row['attempt']}: "
                         "a key is approved once, so the number only goes up")
        elif attempt == row["attempt"] and other:
            found.append(f"{name} was approved with another {', '.join(other)} ({APPROVED}). The hub keeps those, and the installer "
                         f"stops at them. Raise agent_site.attempt of {site_values.INPUTS} in the same change: the site is then paired "
                         "anew (docs/runbooks/relay-agent-runtime.md, \"Pairing anew\")")
    return found


def problems_of_the_pod(root):
    """Another form of the agent's pod while a site is approved. The guards know one form, the one of this commit. The pod that runs has
    the form of the approval until the site is paired anew, so it could not come back, and nothing but that agent destroys its VM."""
    return [f"{name} was approved with another {', '.join(other)} of the VM agent's pod ({APPROVED}), and the guards of this commit refuse the pod "
            "that runs. First the old VM goes and the approval is taken out, then this release comes, then the site is paired anew "
            "(docs/runbooks/relay-agent-runtime.md, \"A release that changes the agent's pod\"). If the hub is down and this release repairs it, "
            "`scripts/relay_agent_runtime.py off` comes first, and it is not reverted (\"The hub is down\")"
            for name, row in json_of(root, APPROVED).items()
            if (other := [part for part, value in agent_pod().items() if row["pod"].get(part) != value])]


def problems_against_main(root):
    """What only main can say of a change, asked before its merge (relay-agent-site-render.yaml): what was approved, and which policy was merged
    for its signature. A tree alone takes a row that was typed, that `render` made anew, or that an approval of this same change got before the site
    changed once more, and any policy with a good signature. A file that the change does not touch is asked nothing: main may have a newer one."""
    git, main, signed, found = site_values.Git(root), "refs/remotes/origin/main", f"{POLICY}/policy.json", []
    code, began = git._run("merge-base", "--all", "HEAD", main)
    if code or not began:
        raise Problem("the commit of origin/main at which this change began cannot be read: what is new in it is not known")
    new = {rel for commit in began.split() for rel in git.differ(commit, [APPROVED, signed])}

    def of_main(rel):
        return json.loads(git.text(main, rel) or "{}")

    rows = json_of(root, APPROVED) if APPROVED in new else {}
    if rows:  # without one main's are not read: `off` takes away a broken one too
        have, (values, _, whole) = of_main(APPROVED), documents(root)
        now = approved_input(root, whole, {name: value for name, value, _ in values}["attempt"], have)
        known = {row["publicKey"]: (name, row) for name, row in have.items()}
        for name, row in rows.items():
            if known.get(row["publicKey"], (name, now.get(name))) != (name, row):
                found.append(f"{APPROVED}: the row of {name} " + (
                    "has the key that main approves, and is not main's row. It says what was approved, and stays until that key or the approval "
                    "goes. For other values the site is paired anew" if row["publicKey"] in known else
                    "has a key that main does not approve yet, and is not what the site is now. Another value or number is merged first, and "
                    "the key that the site then asks with is approved after it") + " (docs/runbooks/relay-agent-runtime.md, \"Pairing anew\")")
    policy = json_of(root, signed)
    if signed in new and set(policy) != {PLACEHOLDER} and canonical(policy) != canonical(of_main(signed)) and (
            canonical(policy["policy"]) != canonical(of_main(REQUEST))):
        found.append(f"{signed} is neither main's nor the signature of the request that main has. {REQUEST} is merged first, and its signature "
                     "comes in the next change. Going back is a newer request with the older content")
    return found


def pair_anew(root):
    """Raise `agent_site.attempt` when what the hub keeps of an approved site changed. -> whether it was."""
    if not problems_of_the_approval(root):
        return False
    text = text_of(root, site_values.INPUTS)
    raised, count = re.subn(r"(?m)^(  attempt: )([0-9]+)$", lambda match: match.group(1) + str(int(match.group(2)) + 1), text)
    if count != 1:
        raise Problem(f"{site_values.INPUTS}: expected exactly one line `attempt`")
    (root / site_values.INPUTS).write_bytes(raised.encode("utf-8"))
    left = problems_of_the_approval(root)
    if left:
        raise Problem("; ".join(left))
    return True


def exceptions(root):
    """The files under kubernetes/ that name the owner's exception outside a comment, but for the one that may."""
    named = re.compile(rb"(?m)^[^#\n]*" + EXCEPTION.encode())
    return sorted(rel for rel in (path.relative_to(root).as_posix() for path in (root / "kubernetes").rglob("*") if path.is_file())
                  if rel != EXCEPTION_FILE and named.search((root / rel).read_bytes()))


def rules_that_refuse_nothing(root):
    """Those of the three rules over the VM agent that are not there once, with one binding and `Deny`. A binding without its rule does nothing, and
    one that says more than these two members (`matchResources`) may leave something out."""
    docs = [doc for doc in yaml.safe_load_all(text_of(root, guards.AGENT_GUARDS)) if doc]
    rules = [doc["metadata"]["name"] for doc in docs if doc["kind"] == "ValidatingAdmissionPolicy"]
    bound = [doc["spec"] for doc in docs if doc["kind"] == "ValidatingAdmissionPolicyBinding"]
    return [name for name in (f"relay-agent-guard-{of}" for of in ("agent", "hub", "installer"))
            if rules.count(name) != 1 or ["Deny" in spec["validationActions"] and set(spec) == {"policyName", "validationActions"}
                                          for spec in bound if spec["policyName"] == name] != [True]]


def problems_of_the_switches(root, rows):
    """Every switch that is on without what it needs. The order is the runbook's; the words say what to do."""
    on, v, missing, found = switches(root), {name: value for name, value, _ in rows}, unset(rows), []

    def need(switch, fine, why):
        if on[switch] and not fine:
            found.append(f"switch `{switch}` is on, and {why}")

    hub = hub_version(root)
    approved = [row["name"] for row in approvals(root)]
    for rel in exceptions(root):
        found.append(f"{rel} names {EXCEPTION}: the owner approved it for one VM agent, and {EXCEPTION_FILE} is the one file for it")
    if on["hub"] != on["approvals"]:
        found.append("the hub's components relay-vm-sites and relay-vm-site-approvals go on and off together: a hub does not start "
                     "with one of them alone")
    need("hub", not missing, "these values are unset: " + ", ".join(missing))
    # A release that has a VM agent has a hub that knows it, so this also keeps out every hub from before VM sites.
    need("hub", v["release_version"] is None or (hub is not None and hub >= number(v["release_version"].removeprefix("v"))),
         f"the hub of {pairing.HUB} is older than the VM agent's release ({RELEASE}): the hub goes first, and back last. An older "
         "hub may not know VM sites, and it does not start on a newer one's database")
    # Relay makes the owner's policy from this manifest, and refuses one without these two. Its installer prints no
    # other, so this holds a part that came another way, the cluster site's manifest above all.
    manifest, wrong = (v["release_part"] or {"runtime": {"manifest": {}}})["runtime"]["manifest"], []
    if (manifest.get("supervisorConfig", {}).get("terminal") or {}).get("managedPi") != 1:
        wrong.append("states no managed Pi")
    if v["release_version"] is not None and manifest.get("version") != v["release_version"].removeprefix("v"):
        wrong.append(f"is of release {manifest.get('version')}, and the VM agent of {v['release_version']}")
    need("hub", v["release_part"] is None or not wrong, f"the worker runtime manifest of {RELEASE_PART} {' and '.join(wrong)}: Relay "
         "makes no fleet policy from it, so the first run would end before switch 4, and another manifest after the "
         "approval is another pairing. The one it takes is what the installer of the VM agent's own release prints")
    # That this file is from the hub's own release is asked by `relay_agent_chart_contract.py check`, once this switch is on.
    known = json_of(root, CHART)["local_model"] or {}
    since = known.get("since") if known.get("statement_sha256") == hashlib.sha256(STATEMENT.encode()).hexdigest() else None
    # The installer is the older of the two, if they differ.
    need("hub", not v["no_token_limit"] or v["release_version"] is None or (
        since is not None and number(v["release_version"].removeprefix("v")) >= number(since.removeprefix("v"))),
        f"{site_values.INPUTS} says `no_token_limit`: {CHART} knows " + (f"that statement since {since}" if since else "no release "
        "with that statement") + ", and an older hub or installer refuses the whole site file")
    need("agent", on["hub"], "the hub's VM sites are off. Going back, the agent is suspended before the hub's side")
    need("agent", is_on(root, APPLIER_UNIT), f"{APPLIER_UNIT} is suspended: its Job makes the login that reads the Proxmox token")
    need("agent", is_on(root, GUARDS_UNIT), f"{GUARDS_UNIT} is suspended: it brings the rules over what the agent and its installer write")
    idle = rules_that_refuse_nothing(root) if on["agent"] else []
    need("agent", not idle, f"these rules of {guards.AGENT_GUARDS} refuse nothing: {', '.join(idle)}. Each is there once, with one binding and "
         "`Deny` for all that it names, before the agent is")
    hosts = yaml.safe_load(text_of(root, site_values.VNETS))["hosts"]
    dark = sorted(node for node in (v["half"] or {"proxmox": {"scope": {"nodes": {}}}})["proxmox"]["scope"]["nodes"]
                  if not hosts[node]["apply"])
    need("agent", not dark, f"{site_values.VNETS} does not apply the network of {', '.join(dark)}: a VM there would have none")
    need("pairing", on["agent"], "the agent's unit is off: the namespace that it reads does not exist")
    need("pairing", v["no_token_limit"], f"{site_values.INPUTS} does not say `no_token_limit`: a site keeps what it was paired with, and "
         "one without a budget and without that statement runs no agent")
    need("pairing", not site_values.not_said(root), f"{site_values.INPUTS} does not say " + ", ".join(
        f"{site_values.MAY_WAIT}.{name}" for name in site_values.not_said(root)) + ": the approval comes with the policy, which is made of them")
    need("policy", v["policy"] is not None, f"{POLICY}/policy.json is the placeholder")
    need("policy", on["hub"] and v["name"] in approved, "the site is not approved: the policy names the paired site")
    need("recovery", on["agent"] and on["policy"], "switch `agent` or switch `policy` is off: run 2 needs an agent that makes VMs")
    if on["agent"] and v["policy"] is not None and not on["policy"]:
        found.append(f"{POLICY}/policy.json is signed, switch `agent` is on and switch `policy` is off: the installer would go on with a policy that "
                     "the hub does not have. The two are one change; going back, the placeholder comes back with it")
    if approved and not on["hub"]:
        found.append(f"{pairing.APPROVALS} approves {', '.join(approved)} and the hub's VM sites are off: before they go off, the "
                     "site's VM is destroyed, its installation is revoked at the hub, and its entry is taken out. If the hub is down, "
                     "`scripts/relay_agent_runtime.py off` makes the one change that is right then")
    if len(approved) > 1:
        found.append(f"{pairing.APPROVALS} approves {len(approved)} sites: one VM agent may vouch for its own VMs, not more")
    return found


def schedule(text, on):
    """A workflow with its schedule, or with the two lines of it as a comment: off is no job at all."""
    return re.sub(r"(?m)^  (?:# )?(schedule:|  - cron: )", rf"  {'' if on else '# '}\1", text)


def recovery(text, on):
    """The agent's overlay with the Job of run 2, or with its line as a comment."""
    return re.sub(r"(?m)^(?:# )?(components: \[recovery\])$", rf"{'' if on else '# '}\1", text)


def written(root, texts, wrong):
    """Write TEXTS and what follows from them. -> the paths written. All of it or nothing: when WRONG names something in the tree of then, or a
    step fails, every file is what it was, and one that cannot be put back is named."""
    before = {rel: (root / rel).read_bytes() for rel in {*texts, *RENDERED}}
    changed = [rel for rel, text in texts.items() if before[rel] != text.encode("utf-8")]
    try:
        for rel in changed:
            (root / rel).write_bytes(texts[rel].encode("utf-8"))
        changed += [rel for rel in render(root) if rel not in changed]
        left = wrong()
        if left:
            raise Problem("not yet, and nothing was written: " + "; ".join(left))
    except BaseException as error:
        stuck = []
        for rel, data in before.items():
            try:
                if (root / rel).read_bytes() != data:
                    (root / rel).write_bytes(data)
            except OSError:
                stuck.append(rel)
        if stuck:
            raise Problem(f"{error}. NOT PUT BACK, take it from the commit: {', '.join(sorted(stuck))}") from error
        raise
    return changed


def on(root, key=None):
    """R2 on, in one change: KEY as the public half of the policy key, no token limit, the hub's side, the agent's unit, and the pairing,
    with the two workflows that look by themselves. -> the paths written. Nothing is written while `check` would refuse the result."""
    if key is not None and not fleet.PEM.fullmatch(key):  # before the first write: the wrong half of a key gets into no file and no message
        raise Problem("the file of --policy-key is not one PEM public key of type Ed25519. Nothing was written, and nothing of it is shown")
    overlay, inputs = text_of(root, pairing.HUB_OVERLAY), text_of(root, site_values.INPUTS)
    names = [name for name in SITE_COMPONENTS if name not in included(root)]
    if names and "components" != list(yaml.safe_load(overlay))[-1]:
        raise Problem(f"{pairing.HUB_OVERLAY}: `components` is not its last list")
    texts = {pairing.HUB_OVERLAY: overlay + "".join(f"- ../../../components/{name}\n" for name in names),
             site_values.INPUTS: re.sub(r"(?m)^  no_token_limit: false$", "  no_token_limit: true", inputs)}
    if key is not None:
        texts[f"{POLICY}/policy-public-key.pub"] = key
    for unit in (UNIT, pairing.SWITCH):
        texts[unit] = re.sub(r"(?m)^  suspend: true$", "  suspend: false", text_of(root, unit))
    for rel in LOOKING.values():
        texts[rel] = schedule(text_of(root, rel), True)
    # The signer is asked for here alone: later the same line is how one stops it.
    stopped = yaml.safe_load(text_of(root, SIGNER))["spec"].get("suspend")
    return written(root, texts, lambda: [
        *check(root)[0], *pairing.problems(root),
        *(f"switch `{name}` is still off" for name in ("hub", "approvals", "agent", "pairing") if not switches(root)[name]),
        *([f"{SIGNER} is suspended, and the first policy is proposed only when its signer has run"] if stopped else [])])


def off(root):
    """Every switch off at once, for a hub that does not start: the hub's components out, no approval, both units suspended, no
    workflow that looks by itself, and no Job of run 2. -> the paths written. The hub's overlay is then what it was before switch 1,
    and so is its render. Like `on`, it does all of it or nothing."""
    names = "|".join((*SITE_COMPONENTS, pathlib.PurePosixPath(POLICY).name))
    line = re.compile(rf"(?:^#[^\n]*\n)*^- \.\./\.\./\.\./components/(?:{names})\n", re.MULTILINE)
    texts = {pairing.HUB_OVERLAY: line.sub("", text_of(root, pairing.HUB_OVERLAY)),
             pairing.APPROVALS: pretty({"version": 1, "approvals": []}), AGENT_OVERLAY: recovery(text_of(root, AGENT_OVERLAY), False),
             APPROVED: pretty({})}  # not left to `render`, which reads the old record first: a broken one must not stop this
    for unit in (UNIT, pairing.SWITCH):
        texts[unit] = re.sub(r"(?m)^  suspend: false$", "  suspend: true", text_of(root, unit))
    for rel in LOOKING.values():
        texts[rel] = schedule(text_of(root, rel), False)
    return written(root, texts, lambda: [f"still on after the change: {name}. Its file is not of the form this command edits: take it out by hand"
                                         for name, value in switches(root).items() if value])


# ---- the commands -----------------------------------------------------------------------------------------------

def check(root, against_main=False):
    """-> (problems, the line that says what is off or unset)."""
    want, rows = rendered(root)
    found = [f"{rel} is stale: run `python scripts/relay_agent_runtime.py render`" for rel, text in want.items()
             if text_of(root, rel) != text]
    found += [*problems_of_the_release(root), *problems_of_the_switches(root, rows), *problems_of_the_approval(root), *problems_of_the_pod(root),
              *problems_of_the_policy(root), *(problems_against_main(root) if against_main else ())]
    on = [name for name, value in switches(root).items() if value]
    missing = unset(rows)
    asked = {name: value for name, value, _ in rows}["attempt"]
    anew = [name for name, row in json.loads(want[APPROVED]).items() if row["attempt"] < asked]
    request, signed_epoch = policy_request(root), policy_of(root)[1]
    waits = request and (signed_epoch or 0) < request["epoch"] and request["epoch"]
    return found, (f"switches on: {', '.join(on) or 'none'}" + (f"; unset: {', '.join(missing)}" if missing else "")
                   + (f"; to be paired anew: {', '.join(anew)}" if anew else "") + (f"; waits for its signature: the policy of epoch {waits}" if waits else ""))


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("render", "show", "example", "off"):
        sub.add_parser(name)
    sub.add_parser("check").add_argument("--against-main", action="store_true")
    sub.add_parser("on").add_argument("--policy-key", type=pathlib.Path, metavar="FILE")
    one = sub.add_parser("guest")
    one.add_argument("--artifact")
    one.add_argument("--agent")
    sub.add_parser("files")
    args = parser.parse_args(argv)
    if args.command == "files":
        print("\n".join(RENDERED))
        return 0
    try:
        if args.command == "check":
            found, said = check(root, args.against_main)
            for line in found:
                print(f"relay_agent_runtime: {line}", file=sys.stderr)
            if not found:
                print(f"relay_agent_runtime: OK ({said})")
            return 1 if found else 0
        if args.command == "example":
            sys.stdout.write(pretty(example(root)))
        elif args.command == "show":
            for name, value, where in sources(root):
                shown = "UNSET" if value is None else canonical(value)
                print(f"{name} = {shown if len(shown) <= 100 else shown[:97] + '...'}    # {where}")
        else:
            if args.command == "guest":
                guest(root, args.artifact, args.agent)
                return 0
            wrote = off(root) if args.command == "off" else []
            if args.command == "on":  # a byte that is no text is no key either, and is shown nowhere
                wrote = on(root, args.policy_key and args.policy_key.read_text(encoding="utf-8", errors="replace"))
            for rel in wrote:
                print(f"relay_agent_runtime: wrote {rel}")
            for rel in render(root):
                print(f"relay_agent_runtime: wrote {rel}")
        return 0
    except PROBLEMS as error:
        print(f"relay_agent_runtime: {error}", file=sys.stderr)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        print(f"relay_agent_runtime: a source is not of its form ({type(error).__name__}: {error})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
