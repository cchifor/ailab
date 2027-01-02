#!/usr/bin/env python3
"""relay_agent_chart_contract.py: the VM parts of the live hub and of the installer, against what Relay's chart renders.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-runtime.md, "At each Relay release". The live hub runs
from this repository's manifests and not from Relay's chart, but the chart is what Relay tests. So the chart is rendered with
THIS estate's values, what it adds for VM sites is written down, and the manifests here are compared with that:

    python scripts/relay_agent_chart_contract.py check                      the manifests against the committed file. CI runs it
    python scripts/relay_agent_chart_contract.py generate --relay DIR       write the chart's part, from a Relay checkout at the hub's
                                                                            release tag
    python scripts/relay_agent_chart_contract.py generate --installer DIR   write the installer's part, from one at the release of the VM
                                                                            agent. Each leaves the other part as it is; both can be given
    python scripts/relay_agent_chart_contract.py check [--relay DIR] [--installer DIR]
                                                                            also: the part is what that checkout renders, and Relay's
                                                                            installer there reads the estate's input

TWO PARTS, EACH FROM ITS OWN RELEASE. The chart is the hub's. The installer that runs is the one of the VM agent's release, which
ansible/relay-agent-vm-image-inputs.yml pins with the guest, or vm-agent-pair.yaml names for that pin, and that can be another one.

WHO RUNS `generate`: whoever proposes the pull request that moves the hub's image or that pin, before it. CI of this repository cannot:
Relay is a private repository, and no credential for it is kept here. `check` says which part is from another release than the one here
and what to run. It fails from the moment that something rests on the part: for both when the hub's VM sites are on, and for the
installer's also when one of the admission rules over the VM agent refuses. So it cannot be left out. Of a pin that moved, CI's values have to
be in vm-guest-release.json before either part can be made: the job relay-agent-site-render prints the patch for them.

THE FILE HOLDS NOTHING OF RELAY BUT DIGESTS. Relay is private and this repository is mirrored in public. So the file has, for
each compared part, the part's name as the manifests here have it and the SHA-256 of what the chart says there. `check` finds
that a part differs. What Relay says instead is printed with `--relay` or `--installer` only, by whoever has the checkout. One answer of
Relay's code is there too, which is a digest itself: the installation that it makes of a site's public key, for a sample key.
The check that a fleet policy is for the approved site stands on it.

A DIFFERENCE IS EITHER REPAIRED OR A ROW OF `DELIBERATE` WITH ITS REASON. A row that no longer differs fails too.

THE OBJECTS THAT THE INSTALLER APPLIES ARE THE SECOND PART, a digest for each. scripts/relay_agent_guards_measure.py asks a real API server
what the admission guards do with them, and it types its own. So the two are compared. What differs at each pairing, release or address is
made neutral before (`applied`), and only when it is what the guards admit: nothing that they refuse looks the same here.

A checkout needs its node_modules, and `generate` needs helm, kustomize and git. Nothing is contacted, and nothing is written into a checkout.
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
CHARTS_RUN = "[0-9a-f]{10}"  # the last word of the names that are another one at each run
INPUT_AT = "/etc/relay-vm-agent-install"  # where the installer reads the site's input: `job.pod.args` has the file in it
FROM = ("relay_commit_sha256", "relay_release")  # what each part is from: a digest of the commit, which is Relay's, and the tag
PROGRAM = "python3 scripts/relay_agent_chart_contract.py"
guards = runtime.guards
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
    f"job.pod.mounts.{INPUT_AT}": "as above: the completed input, not the reviewed one. `without_run` holds what the chart mounts there",
    "job.pod.volumes.hub": "as above",
    "job.pod.volumes.site": "as above",
    "job.pod.volumes.scripts": "as above",
    "job.pod.automountServiceAccountToken": "a container gets the account's token only by a mount of its own: the one that runs "
                                            "this estate's script has none",
    "job.pod.volumes.kubernetes": "as above",
    "job.pod.mounts./var/run/secrets/kubernetes.io/serviceaccount": "as above",
    f"objects.{WAY_OUT}.egress": "the chart opens the API server and the hub by address, which matches neither under Cilium: they are "
                                 "in two policies of their own (kubernetes/apps/relay-agent-runtime/networkpolicy.yaml)",
    "objects.ConfigMap/relay/relay-fleet-policy": "the chart mounts the signed policy and leaves the making of it to whoever signs one: here it "
                                                  "comes from the reviewed file (kubernetes/components/relay-fleet-policy)",
    "objects.ConfigMap/relay-vm-agent/relay-vm-agent-openbao-ca": "for the login that reads the Proxmox token from this estate's vault",
    "objects.ConfigMap/relay-vm-agent/relay-vm-agent-runtime-scripts": "the program of the second init container",
    "guard.agent.mounts./run/relay/enrollment": "Relay's installer adds this one to its base manifest, for a site whose agents get "
                                                "their identity as a file",
}
ITSELF = "the installer writes it by itself and not from its bundle; the guards hold its name"
WRITTEN = {**{f"Secret/relay-vm-agent/relay-vm-agent-{name}": ITSELF for name in ("installation-key-N", "liveness-key", "enrollment-token")},
           **{f"ConfigMap/relay-vm-agent/{name}": ITSELF for name in (
               "relay-vm-agent-proxmox-ca", "relay-vm-agent-hub-client-ca", "relay-vm-site-approval-request", "relay-vm-agent-install-state")}}
# What stands for a name that is another one at each pairing or release -> the kind of the object that has it, and its form, which is the
# one that the admission rules ask for.
GENERATED = {"relay-N-control": ("Namespace", r"relay-[0-9a-f]{8}-control"),
             **{f"{stem}-N": (kind, guards.ended(stem)) for stem, kind in (("relay-vm-agent-config", "ConfigMap"),
                                                                          ("relay-vm-agent-installation-key", "Secret"))}}
THE_SITES, THE_RELEASES, AT_START = "the site's", "the release's", '"relay.vm-agent/read-at-start": '
# Each of these words as JSON has it. An object that comes with one would look like what the word stands for.
RESERVED = (*GENERATED, f'"{THE_SITES}"', f'"{THE_RELEASES}"', f'{AT_START}"N"')
# Of a checkout, what is read as whole directories: there a file that Git ignores counts too. No build of Relay's own writes into them.
WHOLE = ("deploy/helm", "deploy/vm-agent")


# ---- what is compared --------------------------------------------------------------------------------------------

def named(rows, key="name"):
    """{KEY of a row: the rest of it}. Two rows of one key are refused: a mapping would keep the last one and say nothing of the other."""
    out = {row[key]: {name: value for name, value in row.items() if name != key} for row in rows or []}
    if len(out) != len(rows or []):
        raise Problem(f"two rows of one list have the same {key}, of {', '.join(sorted(out))}")
    return out


def put(out, path, value, what="objects"):
    """VALUE gets its place in OUT, and a second one at the same PATH is refused, as `named` does."""
    if path in out:
        raise Problem(f"two of the {what} are {path}")
    out[path] = value


def container(body):
    """One container without its image, which is not the chart's to say."""
    out = {name: value for name, value in body.items() if name not in ("name", "image", "imagePullPolicy", "env", "volumeMounts")}
    out["env"] = {name: row.get("value", row.get("valueFrom")) for name, row in named(body.get("env")).items()}
    out["mounts"] = named(body.get("volumeMounts"), "mountPath")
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
            put(out, key, ordered(d["rules"]))
        elif d["kind"] in ("RoleBinding", "ClusterRoleBinding"):
            put(out, key, {"to": f"{d['roleRef']['kind']}/{d['roleRef']['name']}",
                           "for": [f"{s['kind']}/{s['namespace']}/{s['name']}" for s in d["subjects"]]})
        elif d["kind"] == "ServiceAccount":
            put(out, key, {"automountServiceAccountToken": d.get("automountServiceAccountToken")})
    return out


def job_of(document):
    """The Job, its pod and the pod's one container. What both of the last two have, as `securityContext`, is there twice."""
    spec = {k: v for k, v in document["spec"].items() if k != "template"}
    pod = dict(document["spec"]["template"]["spec"])
    (installer,) = pod.pop("containers")
    pod["volumes"] = named(pod["volumes"])
    inner = {**container(installer), "name": installer["name"]}
    whole = {("ofThePod." if key in inner else "") + key: value for key, value in pod.items()}
    return {"name": document["metadata"]["name"], "namespace": document["metadata"]["namespace"],
            "labels": document["metadata"]["labels"], "podLabels": document["spec"]["template"]["metadata"]["labels"], "spec": spec,
            "pod": {**whole, **inner}}


def specs(documents, namespace):
    """{Kind/namespace/name: {member: value}} of what the installer waits for, of the network that its pod has, and of each ConfigMap, whose
    texts are the site's: its names, and everything beside them. An object of a kind that nothing here compares is refused: a new one of the
    chart would be missing here, and nobody would say so."""
    known = {"Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding", "ServiceAccount", "Job"}  # `rights`, and `job_of`
    out = {}
    for d in documents:
        if d["kind"] in ("Certificate", "NetworkPolicy", "ConfigMap"):
            put(out, f"{d['kind']}/{d['metadata'].get('namespace', namespace)}/{d['metadata']['name']}", d["spec"] if d["kind"] != "ConfigMap" else {
                **{name: value for name, value in d.items() if name not in ("apiVersion", "kind", "metadata")}, "data": sorted(d["data"].keys())})
    strange = sorted({d["kind"] for d in documents} - known - {"Certificate", "NetworkPolicy", "ConfigMap"})
    if strange:
        raise Problem(f"the chart makes a {strange[0]} for VM sites: this script does not know that")
    return out


def numbered(value, run="unset|[0-9a-f]{12}"):
    """VALUE without the part of a name that is this pairing's (the key's Secret) or this run's (the installer's input). RUN is the form of a
    run: the guards ask for this one here, and the chart counts in ten places."""
    text = json.dumps(value)
    if any(name.format("N") in text for name in (runtime.KEY_SECRET, runtime.SITE_INPUT)):
        raise Problem("a name ends with N already, which stands for the pairing or the run here")
    text = re.sub(r"(relay-vm-agent-installation-key-)(?:unset|[0-9a-f]{12})(?![0-9a-z-])", r"\1N", text)
    return json.loads(re.sub(rf"(relay-vm-agent-site-input-)(?:{run})(?![0-9a-z-])", r"\1N", text))


def digests(parts):
    return {path: hashlib.sha256(runtime.canonical(value).encode("utf-8")).hexdigest() for path, value in parts.items()}


def guarded(name, args, mounts):
    """The agent's own container, as the admission guards know it (scripts/relay_agent_guards.py)."""
    rows = named([{"mountPath": path, "volume": volume} for volume, path in mounts], "mountPath")
    return {"container": name, "args": args, "mounts": {path: row["volume"] for path, row in rows.items()}}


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


def without_run(documents):
    """The Job among DOCUMENTS gets the name that it has here, where Flux replaces the one Job and the guards know its name. The chart makes a Job
    for each run, with the run as the last word. It has to be the run of the one site input that is there, and that the Job mounts. Its container
    has to have that input, whole, where it reads it: the comparison leaves this mount out, since the Job here has another volume there."""
    (job,) = [d for d in documents if d["kind"] == "Job"]
    pod = job["spec"]["template"]["spec"]
    name, _, run_of_it = job["metadata"]["name"].rpartition("-")
    inputs = [d["metadata"]["name"] for d in documents if d["kind"] == "ConfigMap" and d["metadata"]["name"].startswith(runtime.SITE_INPUT.format(""))]
    mounted = [v["configMap"]["name"] for v in pod["volumes"] if v["name"] == "site-input"]
    if not re.fullmatch(CHARTS_RUN, run_of_it) or not inputs == mounted == [runtime.SITE_INPUT.format(run_of_it)]:
        raise Problem(f"the chart's Job {job['metadata']['name']} mounts {mounted}, and the site inputs are {inputs}: they have to be one, of one run")
    (installer,) = pod["containers"]
    there = [m for m in installer.get("volumeMounts", []) if m["name"] == "site-input" or m["mountPath"] == INPUT_AT]
    # The number 1 equals True in Python, and it is no boolean to Kubernetes.
    if there != [{"name": "site-input", "mountPath": INPUT_AT, "readOnly": True}] or there[0]["readOnly"] is not True:
        raise Problem(f"the chart's installer reads the site input at {INPUT_AT}, and its mounts of it or there are {runtime.canonical(there)}")
    job["metadata"]["name"] = name
    return job


def by_identity(text, namespace):
    """{(kind, namespace, name): object} of one render. NAMESPACE is what an object that states none gets. Two of one identity are refused here:
    later only the last of them would be there, and whoever counts the objects would find one. So is a role of the cluster, or a binding of one,
    that names a namespace: a cluster ignores it, and here it would be another object than the one of the same name without it."""
    out = {}
    for d in yaml.safe_load_all(text):
        if d:
            if d["kind"] in ("ClusterRole", "ClusterRoleBinding") and "namespace" in d["metadata"]:
                raise Problem(f"the chart names a namespace for the {d['kind']} {d['metadata']['name']}, which has none")
            who = (d["kind"], d["metadata"].get("namespace") or namespace, d["metadata"]["name"])
            if who in out:
                raise Problem(f"the chart makes two objects {'/'.join(who)}")
            out[who] = d
    return out


def rendered_chart(checkout, root):
    """What the chart of `checkout` adds for VM sites, as {path: value}."""
    namespace = runtime.HUB_NAMESPACE
    argv = ["helm", "template", "relay", str(checkout / "deploy/helm"), "--namespace", namespace]
    with tempfile.TemporaryDirectory() as directory:
        values = pathlib.Path(directory, "values.json")
        # Helm 4.1.4 drops a last line without a newline, and says nothing, when its length is a multiple of 4096.
        values.write_text(json.dumps(chart_values(root, input_text(root))) + "\n", encoding="utf-8")
        off, on = (by_identity(text, namespace) for text in (run(argv), run([*argv, "--values", str(values)])))
    hub = ("Deployment", namespace, "relay")
    parts = deployment_additions(*(documents.pop(hub) for documents in (off, on)))
    added = [d for key, d in on.items() if key not in off]
    if any(on.get(key) != d for key, d in off.items()):
        raise Problem("the chart changes another object of the hub for VM sites: this script does not know that")
    job = without_run(added)
    text = (checkout / "deploy/vm-agent/manifests/deployment.yaml").read_text(encoding="utf-8")
    (agent,) = [c for d in yaml.safe_load_all(text) if d and d["kind"] == "Deployment" for c in d["spec"]["template"]["spec"]["containers"]]
    if agent.get("command") or agent.get("env") or agent.get("envFrom"):
        raise Problem("Relay's agent has a command or a variable now, and the admission guards refuse one")
    guard = guarded(agent["name"], agent["args"], [(m["name"], m["mountPath"]) for m in agent["volumeMounts"]])
    return numbered(flat({"hub": parts, "rights": rights(added, namespace), "objects": specs(added, namespace), "job": job_of(job),
                          "guard": {"agent": guard}}), CHARTS_RUN)


# ---- the estate ---------------------------------------------------------------------------------------------------

def component(root, rel):
    """(the patched containers, the volumes) of a component's deployment.yaml."""
    spec = yaml.safe_load(runtime.text_of(root, f"{rel}/deployment.yaml"))["spec"]["template"]["spec"]
    return named(spec["containers"]), named(spec["volumes"])


def config_maps(root):
    """The ConfigMaps of the hub's components and of the agent's tree, by the names before kustomize adds a hash. The agent's copy of the
    signed policy is left out: it is there only while there is a policy, and scripts/relay_agent_runtime.py holds it against the hub's. A generator
    that says more than is read here is refused, as an object of a new kind is, and so are options that a file has for all of its generators."""
    trees = [yaml.safe_load(runtime.text_of(root, f"{rel}/kustomization.yaml"))
             for rel in (runtime.SITES, pairing.COMPONENT, runtime.POLICY, runtime.RUNTIME)]
    rows = [row for tree in trees for row in tree["configMapGenerator"]]
    options = [*(tree.get("generatorOptions") or {} for tree in trees), *(row.get("options", {}) for row in rows)]
    strange = sorted({*(name for row in rows for name in row), *(f"options.{name}" for one in options for name in one)}
                     - {"name", "namespace", "files", "options", "options.labels", "options.disableNameSuffixHash"})
    if strange:
        raise Problem(f"a ConfigMap is generated with `{strange[0]}`: this script does not know that")
    found = [{"kind": "ConfigMap", "metadata": {"namespace": row["namespace"], "name": row["name"]},
              "data": {one.split("=")[0].rpartition("/")[2]: "" for one in row["files"]}} for row in rows]
    return found + [d for d in yaml.safe_load_all(runtime.text_of(root, runtime.GENERATED)) if d and d["kind"] == "ConfigMap"
                    and "config.kubernetes.io/local-config" not in d["metadata"].get("annotations", {})
                    and d["metadata"]["name"] != runtime.REFERENCES["fleetPolicyConfigMap"]]


def estate(root):
    """What the components and the agent's tree add, in the same form, with what the live hub already has."""
    env, mounts, volumes, links = {}, {}, {}, {}
    for rel in (runtime.SITES, pairing.COMPONENT, runtime.POLICY):
        containers, more = component(root, rel)
        patch = container({"name": "relay", **containers["relay"]})
        link = {name: body for name, body in containers.items() if name == LINK}
        for ours, theirs in ((env, patch["env"]), (mounts, patch["mounts"]), (volumes, more), (links, link)):
            for name, value in theirs.items():
                put(ours, name, value, "settings of the hub's components")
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
    objects = specs([*config_maps(root), *(d for d in named_so if d["kind"] == "Certificate" or d["metadata"]["name"] == WAY_OUT.split("/")[2])], None)
    known = guards.AGENT
    guard = guarded(known["container"], known["args"], [mount.split(" ") for mount in known["mounts"]])
    return numbered(flat({"hub": {"env": env, "mounts": mounts, "volumes": volumes, "containers": {LINK: container(links[LINK])}},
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
                        named(c.get("env"))  # refuses two of one name; a later component may set it anew, as kustomize has it
                        yield from c.get("env", [])


# ---- what the installer applies -------------------------------------------------------------------------------------

def applied(documents, root=ROOT, given=(), image=None):
    """{Kind/namespace/name: object}, without what is another one at each pairing or release: the site's own names, what a ConfigMap says, and the
    image. GIVEN are the names of the objects that are not among DOCUMENTS and that the installer writes by itself. IMAGE is the agent's by
    the input, or else the one of the release that runs.

    Nothing gets out of sight by that. A name becomes its N only in the form that the guards admit, as the one name of its kind in all of
    DOCUMENTS, and when an object has it: so each reference points at its object. The ways out of a network policy become one word only when
    they are the guards' own for this site, every destination and port, in their order, and so does the image when it is IMAGE. Anything else
    stays as it is, and differs. An object that has one of these words by itself is refused."""
    def read(rel):
        return runtime.text_of(root, rel)

    text, ways, image, out = json.dumps(documents), guards.ways_out(read), image or guards.release_images(read)[0], {}
    for word in RESERVED:
        if word in text:
            raise Problem(f"an object says {word}, which stands for something else here")
    for neutral, (kind, form) in GENERATED.items():
        whole = re.compile(rf"(?<![0-9A-Za-z-]){form}(?![0-9A-Za-z-])")
        names = set(whole.findall(text))
        if len(names) > 1:
            raise Problem(f"the objects name more than one {neutral}: {', '.join(sorted(names))}")
        if not names <= {*given, *(d["metadata"]["name"] for d in documents if d["kind"] == kind)}:
            raise Problem(f"the objects name {names.pop()}, and no {kind} has that name")
        text = whole.sub(neutral, text)
    for doc in json.loads(re.sub(rf'({re.escape(AT_START)})"[0-9a-f]{{64}}"', r'\1"N"', text)):
        if doc["kind"] == "ConfigMap":
            doc["data"] = sorted(doc["data"].keys())  # which a list of the same words does not have
        if doc["kind"] == "NetworkPolicy" and doc["spec"].get("egress") and doc["spec"]["egress"] == ways.get(doc["metadata"]["name"]):
            doc["spec"]["egress"] = THE_SITES
        if doc["kind"] == "Deployment":
            pod = doc["spec"]["template"]["spec"]
            pod["volumes"] = named(pod["volumes"])
            for one in pod["containers"]:
                one["image"] = THE_RELEASES if one["image"] == image else one["image"]
                one["volumeMounts"] = named(one["volumeMounts"], "mountPath")
        where = [doc["metadata"]["namespace"]] if "namespace" in doc["metadata"] else []
        put(out, "/".join([doc["kind"], *where, doc["metadata"]["name"]]), doc)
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
    """The file: the chart's part, and as its member `installer` the other one, with a release and a commit of its own."""
    document = runtime.json_of(root, CONTRACT)
    if set(document) != {"generated_by", *FROM, "local_model", "installation", "chart", "installer"} \
            or not all(isinstance(document[part], dict) for part in ("chart", "installer")) \
            or set(document["installer"]) != {*FROM, "objects"} or not isinstance(document["installer"]["objects"], dict):
        raise Problem(f"{CONTRACT} is not of its form: run `{PROGRAM} generate` with --relay and --installer")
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


def digest_of(commit):
    return hashlib.sha256(commit.encode("ascii")).hexdigest()


def installers_release(root):
    """(the release, the commit) whose installer makes the next VM agent: the pinned one, or the agent's of a pair that is named for that pin."""
    pinned, pair = runtime.site_values._load(root, runtime.guest_units.INPUTS)[runtime.guest_units.RELEASE_KEY], runtime.guest_units.pair_of_the_pin(root)
    return (pair["agent_release"], pair["agent_commit"]) if pair else (pinned["version"], pinned["commit"])


def moved(root, document):
    """[(whether something rests on it, what it is and what to run)], for each part that is from another release than the one here."""
    hub, on = runtime.manifests(root)["hub_release"], runtime.switches(root)["hub"]
    refuses = any("Deny" in d["spec"]["validationActions"] for d in yaml.safe_load_all(runtime.text_of(root, guards.AGENT_GUARDS))
                  if d and d["kind"].endswith("Binding"))
    rows, number = [], re.match(r"relay-([0-9.]+)-", hub)
    if number is None or document["relay_release"] != f"v{number.group(1)}":
        rows.append((on, f"the chart's part of {CONTRACT} is from {document['relay_release'] or 'no release'}, and the hub is {hub}",
                     "relay", f"v{number.group(1)}" if number else "<the hub's release>"))
    (release, commit), have = installers_release(root), document["installer"]
    if release is not None and (have["relay_release"], have["relay_commit_sha256"]) != (release, digest_of(commit)):
        rows.append((on or refuses, f"the installer's part of {CONTRACT} is from {have['relay_release'] or 'no release'}"
                     + (" at another commit" if have["relay_release"] == release else "") + f", and the VM agent's next installer is of {release}, "
                     f"commit {commit}", "installer", release))
    return [(rests, f"{what}. Make it anew in the same pull request, with <relay> a checkout of Relay: `git -C <relay> checkout {wanted} && "
                    f"npm --prefix <relay> ci && {PROGRAM} generate --{part} <relay>`") for rests, what, part, wanted in rows]


def check(root, said=None, installer=None):
    document = contract(root)
    found = differences(document["chart"], estate(root), said=said) + measured(document["installer"]["objects"], installer)
    if runtime.installation_of(document["installation"]["public_key"]) != document["installation"]["id"]:
        found.append("Relay makes another installation of a site's public key than relay_agent_runtime.py: `installation_of`")
    return found + [line for rests, line in moved(root, document) if rests]


def local_model(checkout, release, before):
    """The statement of a site without a token limit as that release has it, and the first release seen with it. None: it has none."""
    path = checkout / "packages/contracts/vm-sites.ts"
    said = re.search(r'VM_LOCAL_MODEL_STATEMENT\s*=\s*"([^"\\]+)"', path.read_text(encoding="utf-8")) if path.is_file() else None
    if said is None:
        return None
    digest = hashlib.sha256(said.group(1).encode("utf-8")).hexdigest()
    same = before is not None and before["statement_sha256"] == digest
    return {"statement_sha256": digest, "since": (before["since"] if same else None) or release}


def from_checkout(checkout):
    """`FROM` of a checkout in which nothing was changed: the installer takes sources from everywhere in it. Its modules are no part of it."""
    git = ["git", "-C", str(checkout)]
    status = run([*git, "status", "--porcelain", "--untracked-files=normal", "--", ".", ":(exclude)node_modules"]).splitlines()
    ignored = run([*git, "ls-files", "--others", "--ignored", "--exclude-standard", "--", *WHOLE]).splitlines()
    changed = [*(line[3:] for line in status), *ignored]
    if changed:
        raise Problem(f"the Relay checkout {checkout} has changes of its own: {', '.join(changed[:5])}")
    tags = [t for t in run([*git, "tag", "--points-at", "HEAD"]).split() if re.fullmatch(r"v" + runtime.VERSION.pattern, t)]
    return dict(zip(FROM, (digest_of(run([*git, "rev-parse", "HEAD"]).strip()), tags[0] if len(tags) == 1 else None)))


def installers_objects(checkout, root):
    """`applied`, of the bundle that the installer of that checkout makes of the estate's input."""
    given = json.loads(input_text(root))
    return applied(bundle(checkout, root), root, [given["references"]["installationKeySecret"]], given["site"]["release"]["agentImage"]["ref"])


def generated(root, relay=None, installer=None):
    """-> (the file's text with the part of each checkout that is given made anew, the chart's own values, the installer's own objects)."""
    document = {} if relay and installer else contract(root)  # one alone is written beside what the file has of the other
    said = objects = None
    if relay:
        source, said = from_checkout(relay), rendered_chart(relay, root)
        document.update(source, local_model=local_model(relay, source["relay_release"], runtime.json_of(root, CONTRACT).get("local_model")),
                        installation=installation(relay), chart=dict(sorted(digests(said).items())))
    if installer:
        source, objects = from_checkout(installer), installers_objects(installer, root)
        document["installer"] = {**source, "objects": dict(sorted(digests(objects).items()))}
    document["generated_by"] = "scripts/relay_agent_chart_contract.py generate; do not edit"
    order = ("generated_by", *FROM, "local_model", "installation", "chart", "installer")
    return json.dumps({name: document[name] for name in order}, indent=1) + "\n", said, objects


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
    for name in ("check", "generate"):
        one = sub.add_parser(name)
        one.add_argument("--relay", type=pathlib.Path, help="a Relay checkout at the hub's release: the chart's part")
        one.add_argument("--installer", type=pathlib.Path, help="a Relay checkout at the release of the VM agent's installer: the installer's part")
    args = parser.parse_args(argv)
    given = {name: path.resolve() for name, path in (("relay", args.relay), ("installer", args.installer)) if path}
    if args.command == "generate" and not given:
        parser.error("generate needs --relay, --installer or both")
    notes = []
    try:
        text, said, objects = generated(root, **given) if given else (None, None, None)
        if args.command == "generate":
            (root / CONTRACT).write_bytes(text.encode("utf-8"))
        found = check(root, said, objects)
        notes = [line for rests, line in moved(root, contract(root)) if not rests]
        if given and text != runtime.text_of(root, CONTRACT):
            found.append(f"{CONTRACT} is not what this checkout renders: run `{PROGRAM} generate` with the same")
        for checkout in dict.fromkeys(given.values()):
            installer_reads(checkout, root)
    except (Problem, pairing.Problem) as error:
        found = [str(error)]
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        found = [f"a file is not of its form ({type(error).__name__}: {error})"]
    for line in found:
        print(f"relay_agent_chart_contract: {line}", file=sys.stderr)
    for line in notes:
        print(f"relay_agent_chart_contract: nothing rests on it yet, so this is no error: {line}")
    if not found:
        print(f"relay_agent_chart_contract: OK ({len(DELIBERATE)} deliberate differences"
              + (", and Relay's installer reads the input)" if given else ")"))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
