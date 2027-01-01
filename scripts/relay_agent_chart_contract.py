#!/usr/bin/env python3
"""relay_agent_chart_contract.py: the VM parts of the live hub and of the installer, against what Relay's chart renders.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-runtime.md, "At each Relay release". The live hub runs
from this repository's manifests and not from Relay's chart, but the chart is what Relay tests. So the chart is rendered with
THIS estate's values, what it adds for VM sites is written down, and the manifests here are compared with that:

    python scripts/relay_agent_chart_contract.py check                  the manifests against the committed file. CI runs it
    python scripts/relay_agent_chart_contract.py generate --relay DIR   write the file from a Relay checkout at a release tag
    python scripts/relay_agent_chart_contract.py check --relay DIR      also: the file is what that checkout renders, and
                                                                        Relay's installer reads the estate's input

WHO RUNS `generate`: whoever proposes the pull request that moves the hub's image, before it. CI of this repository cannot:
Relay is a private repository, and no credential for it is kept here. `check` refuses a hub with VM sites on whose release is
not the one the file is from, so it cannot be left out.

THE FILE HOLDS NOTHING OF RELAY BUT DIGESTS. Relay is private and this repository is mirrored in public. So the file has, for
each compared part, the part's name as the manifests here have it and the SHA-256 of what the chart says there. `check` finds
that a part differs. What the chart says instead is printed with `--relay` only, by whoever has the checkout. One answer of
Relay's code is there too, which is a digest itself: the installation that it makes of a site's public key, for a sample key.
The check that a fleet policy is for the approved site stands on it.

A DIFFERENCE IS EITHER REPAIRED OR A ROW OF `DELIBERATE` WITH ITS REASON. A row that no longer differs fails too.

THE OBJECTS THAT THE INSTALLER APPLIES ARE THERE TOO, a digest for each. scripts/relay_agent_guards_measure.py asks a real API server what
the admission guards do with them, and it types its own. So the two are compared.

`--relay` needs helm, kustomize, git and that checkout's node_modules. Nothing is contacted, and nothing is written into the checkout.
"""
import argparse
import hashlib
import json
import pathlib
import re
import subprocess
import sys
import tempfile

import yaml

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parents[1] / rel) for rel in ("scripts", "kubernetes/apps/relay-agent-runtime")]
import relay_agent_guards_measure as measure  # noqa: E402
import relay_agent_pairing as pairing  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402
import relay_agent_runtime_input as completing  # noqa: E402

ROOT = runtime.ROOT
CONTRACT = runtime.CHART
INSTALLER = f"{runtime.RUNTIME}/installer.yaml"
LINK = "vm-binding-link"
WAY_OUT = "NetworkPolicy/relay-vm-agent/relay-vm-agent-install"
SAMPLE_GENERATION = "00000000-0000-4000-8000-000000000001"  # not a hub's: the chart puts it into the input only
SAMPLE_EPOCH = "1"
SAMPLE_KEY = "k" * 43  # the form of a site's public key, and nobody's
COMPARED = ("deploy", "scripts", "packages/contracts", "packages/infrastructure-protocol")
Problem = runtime.Problem

# path (or a path and everything below it) -> why this estate differs from the chart.
DELIBERATE = {
    "hub.env.RELAY_RECOVERY_GENERATION_FILE": "the live hub reads the same generation under a path of its own "
                                              "(kubernetes/components/relay-restore-fencing)",
    "hub.volumes.recovery-generation": "as above",
    "hub.mounts./etc/relay/recovery-generation/recovery.json": "as above",
    "hub.env.RELAY_ROUTER_CONNECTIONS_FILE": "the live hub has its Router connections already "
                                             "(kubernetes/components/relay-router-connection)",
    "hub.volumes.router-connections": "as above",
    "hub.mounts./run/relay/router-connections": "as above",
    "hub.volumes.vm-site-approvals": "a Secret made from the reviewed ConfigMap, because the approver's subject is not published "
                                     "(kubernetes/components/relay-vm-site-approvals/approver.yaml)",
    "job.pod.initContainers": "the two put the hub's recovery generation into the reviewed input, which must not hold it "
                              "(kubernetes/apps/relay-agent-runtime/relay_agent_runtime_input.py)",
    "job.pod.mounts./etc/relay-vm-agent-install": "as above: the completed input, not the reviewed one",
    "job.pod.volumes.hub": "as above",
    "job.pod.volumes.site": "as above",
    "job.pod.volumes.scripts": "as above",
    "job.pod.automountServiceAccountToken": "a container gets the account's token only by a mount of its own: the one that runs "
                                            "this estate's script has none",
    "job.pod.volumes.kubernetes": "as above",
    "job.pod.mounts./var/run/secrets/kubernetes.io/serviceaccount": "as above",
    f"objects.{WAY_OUT}.egress": "the chart opens the API server and the hub by address, which matches neither under Cilium: they are "
                                 "in two policies of their own (kubernetes/apps/relay-agent-runtime/networkpolicy.yaml)",
    "guard.agent.mounts./run/relay/enrollment": "Relay's installer adds this one to its base manifest, for a site whose agents get "
                                                "their identity as a file",
}
ITSELF = "the installer writes it by itself and not from its bundle; the guards hold its name"
WRITTEN = {**{f"Secret/relay-vm-agent/relay-vm-agent-{name}": ITSELF for name in ("installation-key-N", "liveness-key", "enrollment-token")},
           **{f"ConfigMap/relay-vm-agent/{name}": ITSELF for name in (
               "relay-vm-agent-proxmox-ca", "relay-vm-agent-hub-client-ca", "relay-vm-site-approval-request", "relay-vm-agent-install-state")}}


# ---- what is compared --------------------------------------------------------------------------------------------

def named(rows, key="name"):
    return {row[key]: {name: value for name, value in row.items() if name != key} for row in rows or []}


def container(body):
    """One container without its image, which is not the chart's to say."""
    out = {name: value for name, value in body.items() if name not in ("name", "image", "imagePullPolicy", "env", "volumeMounts")}
    out["env"] = {row["name"]: row.get("value", row.get("valueFrom")) for row in body.get("env", [])}
    out["mounts"] = {row["mountPath"]: {k: v for k, v in row.items() if k != "mountPath"} for row in body.get("volumeMounts", [])}
    return out


def ordered(rules):
    """The rules of a role, without the order of the rules and of the lists in them."""
    return sorted(({key: sorted(values) for key, values in rule.items()} for rule in rules), key=runtime.canonical)


def rights(documents, namespaces):
    """{Kind/namespace/name: rules or binding} of the roles in `documents`; `namespaces` names those that state none."""
    out = {}
    for d in documents:
        where = "" if d["kind"].startswith("Cluster") else "/" + d["metadata"].get("namespace", namespaces)
        key = f"{d['kind']}{where}/{d['metadata']['name']}"
        if d["kind"] in ("Role", "ClusterRole"):
            out[key] = ordered(d["rules"])
        elif d["kind"] in ("RoleBinding", "ClusterRoleBinding"):
            out[key] = {"to": f"{d['roleRef']['kind']}/{d['roleRef']['name']}",
                        "for": [f"{s['kind']}/{s['namespace']}/{s['name']}" for s in d["subjects"]]}
        elif d["kind"] == "ServiceAccount":
            out[key] = {"automountServiceAccountToken": d.get("automountServiceAccountToken")}
    return out


def job_of(document):
    """The Job, its pod and the pod's one container. What both of the last two have, as `securityContext`, is there twice."""
    spec = {k: v for k, v in document["spec"].items() if k != "template"}
    pod = dict(document["spec"]["template"]["spec"])
    (installer,) = pod.pop("containers")
    pod["volumes"] = named(pod["volumes"])
    inner = {**container(installer), "name": installer["name"]}
    whole = {("ofThePod." if key in inner else "") + key: value for key, value in pod.items()}
    return {"labels": document["metadata"]["labels"], "podLabels": document["spec"]["template"]["metadata"]["labels"], "spec": spec,
            "pod": {**whole, **inner}}


def specs(documents, namespace):
    """{Kind/namespace/name: {member: value}} of what the installer waits for and of the network that its pod has. An object of
    a kind that nothing here compares is refused: a new one of the chart would be missing here, and nobody would say so."""
    known = {"Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding", "ServiceAccount",  # `rights`
             "Job", "ConfigMap"}  # `job_of`; and what the volumes of the two pods name
    out = {f"{d['kind']}/{d['metadata'].get('namespace', namespace)}/{d['metadata']['name']}": d["spec"]
           for d in documents if d["kind"] in ("Certificate", "NetworkPolicy")}
    strange = sorted({d["kind"] for d in documents} - known - {"Certificate", "NetworkPolicy"})
    if strange:
        raise Problem(f"the chart makes a {strange[0]} for VM sites: this script does not know that")
    return out


def numbered(value):
    """VALUE without the part of a name that is this pairing's (the key's Secret) or this run's (the installer's input)."""
    text = re.sub(r"(relay-vm-agent-installation-key-)(?:unset|[0-9a-f]{12})(?![0-9a-z-])", r"\1N", json.dumps(value))
    return json.loads(re.sub(r"(relay-vm-agent-site-input-)(?:unset|[0-9a-f]{10}|[0-9a-f]{12})(?![0-9a-z-])", r"\1N", text))


def digests(parts):
    return {path: hashlib.sha256(runtime.canonical(value).encode("utf-8")).hexdigest() for path, value in parts.items()}


def guarded(name, args, mounts):
    """The agent's own container, as the admission guards know it (scripts/relay_agent_guards.py)."""
    return {"container": name, "args": args, "mounts": {path: volume for volume, path in mounts}}


def flat(value, at=""):
    """{dotted path: leaf}. The members of these maps are compared one by one; anything below them is one value."""
    split = ("", "hub", "hub.env", "hub.volumes", "hub.mounts", "hub.containers", f"hub.containers.{LINK}",
             f"hub.containers.{LINK}.mounts", "rights", "objects", f"objects.{WAY_OUT}", "job", "job.spec", "job.pod", "job.pod.volumes",
             "job.pod.mounts", "guard", "guard.agent", "guard.agent.mounts")
    if at not in split:
        return {at: value}
    out = {}
    for key, inner in value.items():
        out.update(flat(inner, f"{at}.{key}" if at else key))
    return out


# ---- the chart ----------------------------------------------------------------------------------------------------

def run(argv, **options):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", timeout=300, check=False, **options)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Problem(f"{argv[0]} did not run: {type(error).__name__}") from None
    if done.returncode:
        raise Problem(f"{' '.join(argv[:3])} failed: {(done.stderr or done.stdout).strip()[-600:]}")
    return done.stdout


def input_text(root):
    return completing.completed(json.dumps(runtime.example(root)), SAMPLE_GENERATION)


def chart_values(root, text):
    """The chart's values for this estate: the names are the ones the manifests here use."""
    example = runtime.example(root)
    policy, _ = component(root, runtime.POLICY)[1]["fleet-policy"]["projected"]["sources"]  # and the key, whose name is the chart's
    return {"vmSites": {
        "enabled": True, "agentAssertedBinding": True, "siteInput": text,
        "installer": {"image": example["site"]["release"]["agentImage"]["ref"].replace("/vm-agent@", "/vm-agent-install@")},
        "approvals": '{"version":1,"approvals":[]}\n',
        "routerConnections": {"secret": "relay-router-connections"},
        "recoveryGeneration": {"configMap": completing.CONFIGMAP},
        "fleetPolicy": {"configMap": policy["configMap"]["name"], "epoch": SAMPLE_EPOCH,
                        "publicKeyPem": example["fleetBinding"]["readiness"]["policyOwnerPublicKeyPem"]},
    }}


def hub_additions(before, after):
    """What the pod `after` has more than the pod `before`. It is refused when anything else of the pod differs: a changed
    probe, limit or container would show here."""
    def new(rows, old, key="name"):
        known = [row[key] for row in old]
        return [row for row in rows if row[key] not in known]

    (relay_before,), (relay_after,) = ([c for c in spec["containers"] if c["name"] == "relay"] for spec in (before, after))
    env = new(relay_after["env"], relay_before["env"])
    mounts = new(relay_after["volumeMounts"], relay_before["volumeMounts"], "mountPath")
    (link,) = new(after["containers"], before["containers"])
    volumes = new(after["volumes"], before["volumes"])
    left = json.loads(json.dumps(after))
    left["containers"] = [c for c in left["containers"] if c["name"] != link["name"]]
    left["volumes"] = [v for v in left["volumes"] if v not in volumes]
    for c in left["containers"]:
        if c["name"] == "relay":
            c["env"], c["volumeMounts"] = [e for e in c["env"] if e not in env], [m for m in c["volumeMounts"] if m not in mounts]
    if left != before:
        raise Problem("more of the hub's pod changes for VM sites than variables, mounts, volumes and one container")
    if link["image"] != relay_after["image"]:
        raise Problem(f"the container {link['name']} does not run the hub's image")
    return {**container({"env": env, "volumeMounts": mounts}), "volumes": named(volumes), "containers": {link["name"]: container(link)}}


def deployment_additions(before, after):
    """`hub_additions` of two Deployments, which must be the same but for the pod's spec: replicas, strategy, selector, labels."""
    pods = [document["spec"]["template"]["spec"] for document in (before, after)]
    rest = [{**document, "spec": {**document["spec"], "template": {**document["spec"]["template"], "spec": None}}} for document in (before, after)]
    if rest[0] != rest[1]:
        raise Problem("more of the hub's Deployment changes for VM sites than its pod")
    return hub_additions(*pods)


def rendered_chart(checkout, root):
    """What the chart of `checkout` adds for VM sites, as {path: value}."""
    namespace = runtime.HUB_NAMESPACE
    argv = ["helm", "template", "relay", str(checkout / "deploy/helm"), "--namespace", namespace]
    with tempfile.TemporaryDirectory() as directory:
        values = pathlib.Path(directory, "values.json")
        # Helm 4.1.4 drops a last line without a newline, and says nothing, when its length is a multiple of 4096.
        values.write_text(json.dumps(chart_values(root, input_text(root))) + "\n", encoding="utf-8")
        off, on = ({(d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]): d for d in yaml.safe_load_all(text) if d}
                   for text in (run(argv), run([*argv, "--values", str(values)])))
    hub = ("Deployment", None, "relay")
    parts = deployment_additions(*(documents.pop(hub) for documents in (off, on)))
    added = [d for key, d in on.items() if key not in off]
    if any(on.get(key) != d for key, d in off.items()):
        raise Problem("the chart changes another object of the hub for VM sites: this script does not know that")
    (job,) = [d for d in added if d["kind"] == "Job"]
    text = (checkout / "deploy/vm-agent/manifests/deployment.yaml").read_text(encoding="utf-8")
    (agent,) = [c for d in yaml.safe_load_all(text) if d and d["kind"] == "Deployment" for c in d["spec"]["template"]["spec"]["containers"]]
    if agent.get("command") or agent.get("env") or agent.get("envFrom"):
        raise Problem("Relay's agent has a command or a variable now, and the admission guards refuse one")
    guard = guarded(agent["name"], agent["args"], [(m["name"], m["mountPath"]) for m in agent["volumeMounts"]])
    return numbered(flat({"hub": parts, "rights": rights(added, namespace), "objects": specs(added, namespace), "job": job_of(job),
                          "guard": {"agent": guard}}))


# ---- the estate ---------------------------------------------------------------------------------------------------

def component(root, rel):
    """(the patched containers, the volumes) of a component's deployment.yaml."""
    spec = yaml.safe_load(runtime.text_of(root, f"{rel}/deployment.yaml"))["spec"]["template"]["spec"]
    return named(spec["containers"]), named(spec["volumes"])


def estate(root):
    """What the components and the agent's tree add, in the same form, with what the live hub already has."""
    env, mounts, volumes, link = {}, {}, {}, None
    for rel in (runtime.SITES, pairing.COMPONENT, runtime.POLICY):
        containers, more = component(root, rel)
        patch = container({"name": "relay", **containers["relay"]})
        env.update(patch["env"])
        mounts.update(patch["mounts"])
        volumes.update(more)
        link = containers.get(LINK, link)
    env["RELAY_FLEET_POLICY_EPOCH"] = SAMPLE_EPOCH  # the generator writes this one from the signed policy, and the Job's below
    # The live hub's own: any component or the Deployment itself.
    for row in live_env(root):
        if row["name"] == "RELAY_INFRASTRUCTURE_INSTALLATIONS":
            env[row["name"]] = row["value"]
    documents = [d for rel in (INSTALLER, f"{runtime.SITES}/installer-role.yaml")
                 for d in yaml.safe_load_all(runtime.text_of(root, rel)) if d]
    (job,) = [d for d in documents if d["kind"] == "Job"]
    (installer,) = job["spec"]["template"]["spec"]["containers"]
    installer["args"][2] = SAMPLE_EPOCH
    roles = rights([d for d in documents if d["kind"] != "Job"], None)
    # The one Role that is not the chart's; its own test holds what it says.
    for kind in ("Role", "RoleBinding"):
        roles.pop(f"{kind}/{runtime.HUB_NAMESPACE}/relay-vm-agent-recovery-generation")
    named_so = [d for rel in (f"{runtime.SITES}/client-certificate.yaml", f"{runtime.RUNTIME}/networkpolicy.yaml")
                for d in yaml.safe_load_all(runtime.text_of(root, rel)) if d]
    objects = specs([d for d in named_so if d["kind"] == "Certificate" or d["metadata"]["name"] == WAY_OUT.split("/")[2]], None)
    known = runtime.guards.AGENT
    guard = guarded(known["container"], known["args"], [mount.split(" ") for mount in known["mounts"]])
    return numbered(flat({"hub": {"env": env, "mounts": mounts, "volumes": volumes, "containers": {LINK: container(link)}},
                          "rights": roles, "objects": objects, "job": job_of(job), "guard": {"agent": guard}}))


def live_env(root):
    """The variables of the relay container in the Deployment and in each component the hub's overlay includes."""
    base = pathlib.PurePosixPath(pairing.HUB_OVERLAY).parent
    overlay = yaml.safe_load(runtime.text_of(root, pairing.HUB_OVERLAY))
    files = [root / pairing.HUB] + [path for row in overlay.get("components", [])
                                    for path in sorted((root / base / row).resolve().glob("*.yaml"))]
    for path in files:
        for d in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if isinstance(d, dict) and d.get("kind") == "Deployment" and d["metadata"]["name"] == "relay":
                for c in d["spec"]["template"]["spec"].get("containers", []):
                    if c["name"] == "relay":
                        yield from c.get("env", [])


# ---- what the installer applies -------------------------------------------------------------------------------------

def applied(documents):
    """{Kind/namespace/name: object}, without what is another one at each pairing or release: the site's own names, what a ConfigMap says, and the
    image. The addresses are left out too: tests compare them with the input."""
    out = {}
    for doc in documents:
        text = re.sub(r"relay-[0-9a-f]{8}-control", "relay-N-control", json.dumps(doc))
        text = re.sub(r"relay-vm-agent-config-[a-z0-9]{10}", "relay-vm-agent-config-N", text)
        doc = numbered(json.loads(re.sub(r'("relay\.vm-agent/read-at-start": )"[0-9a-f]{64}"', r'\1"N"', text)))
        if doc["kind"] == "ConfigMap":
            doc["data"] = sorted(doc["data"])
        for rule in doc["spec"].get("egress", []) if doc["kind"] == "NetworkPolicy" else []:
            if all(set(peer) == {"ipBlock"} for peer in rule["to"]):
                rule["to"] = sorted({member for peer in rule["to"] for member in peer["ipBlock"]})
        if doc["kind"] == "Deployment":
            pod = doc["spec"]["template"]["spec"]
            pod["volumes"] = named(pod["volumes"])
            for one in pod["containers"]:
                del one["image"]
                one["volumeMounts"] = named(one["volumeMounts"], "mountPath")
        where = [doc["metadata"]["namespace"]] if "namespace" in doc["metadata"] else []
        out["/".join([doc["kind"], *where, doc["metadata"]["name"]])] = doc
    return out


def places(ours, theirs, at=""):
    """Where two values differ, and what they say there."""
    if isinstance(ours, dict) and isinstance(theirs, dict):
        return [line for key in sorted({*ours, *theirs}) for line in places(ours.get(key), theirs.get(key), f"{at}.{key}")]
    if isinstance(ours, list) and isinstance(theirs, list) and len(ours) == len(theirs):
        return [line for n, pair in enumerate(zip(ours, theirs)) for line in places(*pair, f"{at}[{n}]")]
    return [] if ours == theirs else [f"{at}: {runtime.canonical(ours)[:200]} here, {runtime.canonical(theirs)[:200]} there"]


# ---- the comparison -----------------------------------------------------------------------------------------------

def covers(row, path):
    return path == row or path.startswith(row + ".")


def differences(chart, here, deliberate=None, said=None):
    """What differs from the digests of the chart and is no row of `deliberate`, and each row that no difference needs. SAID:
    the chart's own values, for whoever has them."""
    rows = DELIBERATE if deliberate is None else deliberate
    mine = digests(here)
    differing = [path for path in sorted({*chart, *mine}) if chart.get(path) != mine.get(path)]
    found = [f"{path}: " + ("not in the chart" if path not in chart else "missing here" if path not in mine else
                            f"the chart has another value than {runtime.canonical(here[path])[:200]}"
                            + (f": {runtime.canonical(said[path])[:200]}" if said else ""))
             for path in differing if not any(covers(row, path) for row in rows)]
    return found + [f"{row}: listed as a deliberate difference, and there is none" for row in rows
                    if not any(covers(row, path) for path in differing)]


def contract(root):
    document = runtime.json_of(root, CONTRACT)
    if set(document) != {"generated_by", "relay_commit_sha256", "relay_release", "local_model", "installation", "chart", "installer"} \
            or not all(isinstance(document[part], dict) for part in ("chart", "installer")):
        raise Problem(f"{CONTRACT} is not of its form")
    return document


def measured(theirs, said=None):
    """What differs between the objects that the guards are measured with and THEIRS, the digests of the ones that the installer applies. SAID: its
    own objects, for whoever has them."""
    ours = applied(measure.agent_objects())
    mine, found = digests(ours), []
    for path in sorted({*theirs, *mine}):
        if path in WRITTEN and path in mine and path not in theirs:
            continue
        if path in WRITTEN or theirs.get(path) != mine.get(path):
            why = "the installer does not apply it" if path not in theirs else "it is not asked about" if path not in mine else \
                "the installer applies another one"
            found.append(f"scripts/relay_agent_guards_measure.py, agent_objects: {path}: {why}"
                         + "".join(f"\n    {line}" for line in (places(ours[path], said[path]) if said and path in said and path in ours else [])))
    return found + [f"{path}: listed as written by the installer itself, and nobody asks about it" for path in WRITTEN if path not in mine]


def check(root, said=None, installer=None):
    document = contract(root)
    found = differences(document["chart"], estate(root), said=said) + measured(document["installer"], installer)
    if runtime.installation_of(document["installation"]["public_key"]) != document["installation"]["id"]:
        found.append("Relay makes another installation of a site's public key than relay_agent_runtime.py: `installation_of`")
    hub = re.match(r"relay-([0-9.]+)-", runtime.manifests(root)["hub_release"])
    if runtime.switches(root)["hub"] and (hub is None or document["relay_release"] != "v" + hub.group(1)):
        found.append(f"{CONTRACT} is from {document['relay_release'] or 'no release'}, and the hub is "
                     f"{runtime.manifests(root)['hub_release']}: run `generate` in a Relay checkout of the hub's release")
    return found


def local_model(checkout, release, before):
    """The statement of a site without a token limit as that release has it, and the first release seen with it. None: it has none."""
    path = checkout / "packages/contracts/vm-sites.ts"
    said = re.search(r'VM_LOCAL_MODEL_STATEMENT\s*=\s*"([^"\\]+)"', path.read_text(encoding="utf-8")) if path.is_file() else None
    if said is None:
        return None
    digest = hashlib.sha256(said.group(1).encode("utf-8")).hexdigest()
    same = before is not None and before["statement_sha256"] == digest
    return {"statement_sha256": digest, "since": (before["since"] if same else None) or release}


def from_checkout(checkout, root):
    """-> (the file's text, the chart's own values, the installer's own objects)."""
    checkout = checkout.resolve()
    git = ["git", "-C", str(checkout)]
    if run([*git, "status", "--porcelain", "--", *COMPARED]).strip():
        raise Problem(f"the Relay checkout has changes of its own under {', '.join(COMPARED)}")
    tags = [t for t in run([*git, "tag", "--points-at", "HEAD"]).split() if re.fullmatch(r"v" + runtime.VERSION.pattern, t)]
    release = tags[0] if len(tags) == 1 else None
    said, objects = rendered_chart(checkout, root), applied(bundle(checkout, root))
    return json.dumps({
        "generated_by": "scripts/relay_agent_chart_contract.py generate; do not edit",
        "relay_commit_sha256": hashlib.sha256(run([*git, "rev-parse", "HEAD"]).strip().encode("ascii")).hexdigest(),
        "relay_release": release,
        "local_model": local_model(checkout, release, runtime.json_of(root, CONTRACT).get("local_model")),
        "installation": installation(checkout),
        "chart": dict(sorted(digests(said).items())),
        "installer": dict(sorted(digests(objects).items())),
    }, indent=1) + "\n", said, objects


def relays_node(checkout):
    tsx = checkout / "node_modules/tsx/dist/cli.mjs"
    if not tsx.is_file():
        raise Problem("the Relay checkout has no node_modules: run its `npm ci` first")
    return ["node", str(tsx)]


def installation(checkout):
    """Which installation Relay makes of a site's public key: its answer for one key that is nobody's."""
    module = (checkout / "packages/infrastructure-protocol/cluster-pairing.ts").as_uri()
    with tempfile.TemporaryDirectory() as directory:
        path = pathlib.Path(directory, "ask.mjs")
        path.write_text(f"import {{ clusterInstallationId }} from {json.dumps(module)};\n"
                        f"console.log(clusterInstallationId({json.dumps(SAMPLE_KEY)}));\n", encoding="utf-8")
        return {"public_key": SAMPLE_KEY, "id": run([*relays_node(checkout), str(path)], cwd=checkout).strip()}


TAKEN = "{ BUNDLE_OPTIONS, completed, placeholders, readInput, withoutDelivered, writeVmAgentSiteBundle }"
BUNDLE = f'import {TAKEN} from "./install.mts";' + """
import { createHash } from "node:crypto";
import { readFile, writeFile } from "node:fs/promises";
const { raw, input } = await readInput("input.json");
await writeFile("site.json", JSON.stringify(completed(raw, input, placeholders(input))));
const pin = createHash("sha256").update(await readFile("site.json")).digest("hex");
await writeVmAgentSiteBundle("site.json", pin, "bundle", undefined, BUNDLE_OPTIONS);
await withoutDelivered("bundle");
"""


def bundle(checkout, root):
    """Every object of the bundle that Relay's installer renders from the estate's input and applies, as kustomize builds it. Its values of a key and
    of an approval are the ones that it renders with itself before there are any. It exports none of these functions, so they are taken from a
    copy of its file."""
    with tempfile.TemporaryDirectory() as directory:
        here = pathlib.Path(directory)
        (here / "node_modules").symlink_to(checkout / "node_modules", target_is_directory=True)
        source = re.sub(r'(?m)^(.*\bfrom )"(\.\.?/[^"]+)\.js";$',
                        lambda found: f'{found[1]}"{(checkout / "scripts" / found[2]).as_uri()}.ts";',
                        (checkout / "scripts/vm-agent-install.ts").read_text(encoding="utf-8"))
        (here / "install.mts").write_text(f"{source}\nexport {TAKEN};\n", encoding="utf-8")
        (here / "ask.mjs").write_text(BUNDLE, encoding="utf-8")
        (here / "input.json").write_bytes(input_text(root).encode("utf-8"))
        run([*relays_node(checkout), "ask.mjs"], cwd=here)
        return [doc for part in ("control", "hub", "kubernetes") for doc in yaml.safe_load_all(run(["kustomize", "build", str(here / "bundle" / part)]))
                if doc]


def installer_reads(checkout, root):
    """Relay's installer reads the estate's input and prints its plan. `plan` calls nothing."""
    with tempfile.TemporaryDirectory() as directory:
        path = pathlib.Path(directory, "site.json")
        path.write_bytes(input_text(root).encode("utf-8"))
        said = run([*relays_node(checkout), "scripts/vm-agent-install.ts", "plan", str(path)], cwd=checkout)
    if json.loads(said.strip().splitlines()[-1]).get("event") != "plan":
        raise Problem("Relay's installer does not accept the estate's input")


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check").add_argument("--relay", type=pathlib.Path)
    sub.add_parser("generate").add_argument("--relay", type=pathlib.Path, required=True)
    args = parser.parse_args(argv)
    try:
        text, said, objects = from_checkout(args.relay, root) if args.relay else (None, None, None)
        if args.command == "generate":
            (root / CONTRACT).write_bytes(text.encode("utf-8"))
        found = check(root, said, objects)
        if args.relay:
            if text != runtime.text_of(root, CONTRACT):
                found.append(f"{CONTRACT} is not what this Relay checkout renders: run `generate`")
            installer_reads(args.relay.resolve(), root)
    except (Problem, pairing.Problem) as error:
        found = [str(error)]
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        found = [f"a file is not of its form ({type(error).__name__}: {error})"]
    for line in found:
        print(f"relay_agent_chart_contract: {line}", file=sys.stderr)
    if not found:
        print(f"relay_agent_chart_contract: OK ({len(DELIBERATE)} deliberate differences"
              + (", and Relay's installer reads the input)" if args.relay else ")"))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
