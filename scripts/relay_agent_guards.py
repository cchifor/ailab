"""The table of known workloads in kubernetes/apps/relay-agent-guards/guards.yaml, read from the manifests themselves.

The admission guards admit a workload by its name, its service account and the digest of every image. All three are
already in the trees, so nobody types them again: scripts/relay_agent_site.py writes the block between BEGIN and END
(`render`), and its `check` fails while the block says anything else.

The second block is the forge's public key, which the guard of the verified source compares (scripts/relay_agent_source.py).
"""
import base64

import yaml

import relay_agent_source as source

APPS = "kubernetes/apps"
GUARDS = f"{APPS}/relay-agent-guards/guards.yaml"
ESTATE = f"{APPS}/relay-agent-guards/estate.yaml"  # the guards that look at live parts outside these namespaces
NAMESPACES = ("relay-agent-sdn", "relay-agent-vm", "relay-agent-sdn-controller", "relay-agent-vm-controller",
              "relay-agent-release", "relay-agent-gate", "relay-agent-bootstrap")
TREES = tuple(f"{APPS}/{name}" for name in ("relay-agent-iac", "relay-agent-release", "relay-agent-jobs",
                                            "relay-agent-pairing"))
#: The files of those trees that hold a workload. A test finds one that is not here.
WORKLOADS = tuple(f"{APPS}/{rel}.yaml" for rel in (
    "relay-agent-iac/controller-sdn", "relay-agent-iac/controller-vm",
    "relay-agent-release/host-signer-cronjob", "relay-agent-release/report-server",
    "relay-agent-jobs/change-notice-cronjob", "relay-agent-jobs/image-build-job", "relay-agent-jobs/parity-probe-job",
    "relay-agent-jobs/r1-gate-job", "relay-agent-pairing/collector-cronjob"))
SITE = f"{APPS}/relay-agent-jobs/probe-config.yaml"  # the gate's run and image
RUNNER = "tf-runner"
GATE_JOB = "relay-agent-vm-gate-r1-unset"  # the committed name; kustomize writes the run over its last word
RELEASE = "kubernetes/infra/relay-agent-identity/vm-agent-release.yaml"  # the Relay release that runs: both images
INSTALL_JOB = "relay-vm-agent-install"
UNSET = "registry.invalid/{}:unset"  # `.invalid` never resolves (RFC 2606)
AGENT = {
    "namespace": "relay-vm-agent",
    "name": "relay-vm-agent",
    "container": "agent",
    "args": ["/etc/relay-vm-agent/config.json"],
    "mounts": ["config /etc/relay-vm-agent", "enrollment-token /run/relay/enrollment", "fleet-policy /run/relay/fleet-policy",
               "fleet-tls /run/relay/fleet-tls", "hub-client-ca /run/relay/hub-client-ca",
               "installation-key /run/relay/installation", "kubernetes /run/relay/kubernetes", "liveness-key /run/relay/liveness",
               "proxmox-ca /run/relay/proxmox-ca", "proxmox-token /run/relay/proxmox", "tmp /tmp"],
}
BEGIN = "    # BEGIN GENERATED (scripts/relay_agent_site.py render)\n"
END = "    # END GENERATED\n"
KEY_BEGIN = "    # BEGIN GENERATED KEY (scripts/relay_agent_site.py render)\n"
KEY_END = "    # END GENERATED KEY\n"


def pod_of(doc):
    spec = doc["spec"]
    if doc["kind"] == "CronJob":
        spec = spec["jobTemplate"]["spec"]
    return spec["template"]["spec"]


def objects(read, files):
    """Every object of FILES. The gate's Job has the run, as the last word of its name, and the image that kustomize writes into it: two
    replacements of relay-agent-jobs/kustomization.yaml, and a test compares them. The measurement of the guards takes it from here too."""
    site, = [doc["data"] for doc in yaml.safe_load_all(read(SITE)) if doc["metadata"]["name"] == "relay-agent-jobs-site"]
    found = [doc for rel in files for doc in yaml.safe_load_all(read(rel)) if doc]
    for job in (doc for doc in found if (doc["kind"], doc["metadata"]["name"]) == ("Job", GATE_JOB)):
        job["metadata"]["name"] = f"{GATE_JOB.rpartition('-')[0]}-{site['gate_run']}"
        container, = [one for one in pod_of(job)["containers"] if one["name"] == "gate"]
        container["image"] = site["gate_image"]
    return found


def table(read):
    """-> ({namespace: the names of its workloads}, {namespace: {service account: its images}})."""
    names = {namespace: set() for namespace in NAMESPACES}
    known = {namespace: {} for namespace in NAMESPACES}
    for doc in objects(read, WORKLOADS):
        kind, name, namespace = doc["kind"], doc["metadata"]["name"], doc["metadata"].get("namespace")
        if kind == "HelmRelease":  # the one release: a controller, and the runner image that it starts beside it
            values, watched = doc["spec"]["values"], namespace.removesuffix("-controller")
            names[namespace].add(name)
            known[namespace][name] = {"{repository}:{tag}".format(**values["image"])}
            known[watched][RUNNER] = {"{repository}:{tag}".format(**values["runner"]["image"])}
        elif kind in ("CronJob", "Job", "Deployment"):
            pod = pod_of(doc)
            images = {c["image"] for c in (*pod.get("initContainers", ()), *pod["containers"])}
            names[namespace].add(name)
            known[namespace].setdefault(pod["serviceAccountName"], set()).update(images)
    return ({k: sorted(v) for k, v in names.items()},
            {k: {account: sorted(images) for account, images in sorted(v.items())} for k, v in known.items()})


def with_key(current, key):
    """CURRENT, a guards file, with KEY, the text of forge.asc, in the block that the guard of the source compares."""
    if current.count(KEY_BEGIN) != 1 or current.count(KEY_END) != 1:
        raise ValueError(f"{GUARDS}: expected one BEGIN GENERATED KEY and one END GENERATED KEY line")
    data = base64.b64encode(key.encode("utf-8")).decode("ascii")
    parts = [f"        '{data[at:at + 96]}'" for at in range(0, len(data), 96)]
    head, rest = current.split(KEY_BEGIN)
    return (head + KEY_BEGIN + "    - name: key\n      expression: >-\n" + " +\n".join(parts) + "\n" + KEY_END
            + rest.split(KEY_END)[1])


def text(read):
    """The whole guards file, with the two blocks as the manifests say."""
    names, known = table(read)
    current = read(GUARDS)
    if current.count(BEGIN) != 1 or current.count(END) != 1:
        raise ValueError(f"{GUARDS}: expected one BEGIN GENERATED and one END GENERATED line")
    current = with_key(current, read(source.KEY))
    lines = ["    # The known workloads of each namespace.", "    - name: names", "      expression: >-", "        {"]
    lines += [f"          '{ns}': [{', '.join(repr(n) for n in names[ns])}]," for ns in NAMESPACES]
    lines[-1] = lines[-1].removesuffix(",")
    lines += ["        }", "    # The images of each service account, by digest.", "    - name: known",
              "      expression: >-", "        {"]
    for ns in NAMESPACES:
        lines.append(f"          '{ns}': {{")
        for account, images in known[ns].items():
            lines += [f"            '{account}': ["] + [f"              '{image}'," for image in images]
            lines[-1] = lines[-1].removesuffix(",")
            lines.append("            ],")
        lines[-1] = lines[-1].removesuffix(",")
        lines.append("          },")
    lines[-1] = lines[-1].removesuffix(",")
    lines.append("        }")
    before, rest = current.split(BEGIN)
    return before + BEGIN + "\n".join(lines) + "\n" + END + rest.split(END)[1]
