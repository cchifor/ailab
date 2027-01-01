#!/usr/bin/env python3
"""Asks a REAL Kubernetes API server what the admission guards of the Relay agent VM applier and of the VM agent admit and refuse.

    python3 scripts/relay_agent_guards_measure.py --bin DIR        DIR holds `kube-apiserver` and `etcd`

It starts the two on 127.0.0.1 in a temporary directory, with nothing else of a cluster, loads the committed guards
(kubernetes/apps/relay-agent-guards), and then writes, as each writer of the real cluster would,

  * every object of the five trees, as Flux: all of them must be admitted;
  * what the controllers of Kubernetes, Flux, External Secrets, cert-manager and Velero make of them, and what Relay's
    installer makes of the VM agent: admitted;
  * the life of Flux and External Secrets, whose accounts the guards trust: an upgrade, an eviction, a restart, a repair;
  * each thing the guards are there for: refused, and by the guard that is named;
  * the approval of a plan that the tree holds, if it holds one, as the update of a workspace that waits: admitted;
  * the same for the rule over the first applier's Terraform object (kubernetes/apps/tofu-controller/approval.yaml);
  * the emergency stop of the applier and its way back (docs/runbooks/relay-agent-applier.md), as the operator: admitted;
  * a guard that refuses too much, and the commit that repairs it: admitted.

The definitions of the two Flux kinds are the cluster's own (clusters/ai/flux-system/gotk-components.yaml), so what the server
adds by default is seen by the guards here as there. The server is authorised to allow everything, so a refusal is the guards' alone. It proves nothing about RBAC. Take the
binaries from the images registry.k8s.io/kube-apiserver and registry.k8s.io/etcd at the cluster's version
(.gitea/workflows/relay-agent-guards.yaml does). Exit 1 when one answer is not the expected one.
"""
import argparse
import base64
import copy
import json
import pathlib
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_guards as guards  # noqa: E402

TERRAFORM = "infra.contrib.fluxcd.io/v1alpha2"
CORE = {"ConfigMap", "Secret", "ServiceAccount", "Service", "Pod", "Namespace", "ReplicationController"}
KUBE, FLUX = "system:serviceaccount:kube-system:", "system:serviceaccount:flux-system:"
KUSTOMIZE, HELM = FLUX + "kustomize-controller", FLUX + "helm-controller"
ESO = "system:serviceaccount:external-secrets:external-secrets"
OWNER = "a-person-with-cluster-admin"
OPERATOR = ("admin", ("system:masters",))  # the client certificate of the cluster's admin kubeconfig
BOOTSTRAP = ("relay-agent-iac-bootstrap", "relay-agent-release-key-read")  # accounts of LOGINS, no pod's
NEVER, WORKLOADS, OBJECTS, TOKENS, STORES, UNITS, SOURCE, AGENTS, INSTALLERS, HUBS = (
    "relay-agent-guard-" + name for name in ("never", "workloads", "objects", "tokens", "stores", "units", "source", "agent", "installer", "hub"))
SOURCE_TREE = "kubernetes/apps/relay-agent-source"
PIN = "0123456789" * 4
SDN, VM, VMC, RELEASE, GATE = ("relay-agent-sdn", "relay-agent-vm", "relay-agent-vm-controller", "relay-agent-release",
                               "relay-agent-gate")
LOGINS = "relay-agent-bootstrap"  # a namespace, and the audience of its two accounts
APPROVAL, PINNED = "relay-agent-iac-approval", "relay-agent-iac-approval-pin"
IAC = "kubernetes/apps/relay-agent-iac"
#: The files of the three workspaces, with the Flux unit and the namespace of each.
WORKSPACES = {"sdn/terraform-sdn.yaml": ("relay-agent-iac-sdn", SDN), "vm/terraform-template.yaml": ("relay-agent-iac-vm", VM),
              "vm/terraform-pool.yaml": ("relay-agent-iac-vm", VM)}
APPROVED, SERIAL = "relay-agent-iac/approved-spec-sha256", "relay-agent-iac/approval-serial"
#: With one of these on an object in the cluster Flux leaves it as it is (`disabled`, `Ignore`), and says Ready.
MARKS = ("kustomize.toolkit.fluxcd.io/reconcile", "kustomize.toolkit.fluxcd.io/ssa")
MARKED = ((MARKS[0], "disabled"), (MARKS[0], "Disabled"), (MARKS[1], "Ignore"), (MARKS[1], "Merge"))
LOOK = {"metadata": {"annotations": {"reconcile.fluxcd.io/requestedAt": "2026-01-01T00:00:00Z"}}}
ACCOUNTS, IDENTITIES, READERS = ("relay-agent-guard-" + name for name in ("accounts", "identities", "readers"))
#: The first applier (docs/runbooks/tofu-controller.md): the namespace of its proof, and the rule over the object there.
FIRST, DECIDES = "tofu-controller-proof", "tofu-controller-proof-approval"
FIRST_RULE = "kubernetes/apps/tofu-controller/approval.yaml"
GOTK = "kubernetes/apps/clusters/ai/flux-system/gotk-components.yaml"
CLUSTER = {"Namespace", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding", "CustomResourceDefinition",
           "ClusterSecretStore", "ClusterExternalSecret", "ClusterRole", "ClusterRoleBinding"}
AGENT = guards.AGENT["namespace"]
INSTALLER = f"system:serviceaccount:{AGENT}:{guards.INSTALL_JOB}"
RBAC, NETWORK, CERT = "rbac.authorization.k8s.io/v1", "networking.k8s.io/v1", "cert-manager.io/v1"
LEVEL = "pod-security.kubernetes.io/enforce"


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def documents(tree):
    """Every object of a tree, as the files that its kustomization.yaml lists hold them, and the two Jobs as it writes them: the gate's with
    its run and its image, the installer's with its image."""
    listed = yaml.safe_load(read(f"{tree}/kustomization.yaml"))["resources"]
    return guards.objects(read, [f"{tree}/{name}" for name in listed if name.endswith(".yaml")])


def workspace(rel):
    """A workspace as it was before the approval that its file holds: an approval is an update of an object that waits, and no object
    is made with one. Without an approval it is as the file says."""
    doc = yaml.safe_load(read(f"{IAC}/{rel}"))
    notes = doc["metadata"]["annotations"]
    if doc["spec"]["approvePlan"] or notes[APPROVED]:
        doc["spec"]["approvePlan"], notes[APPROVED], notes[SERIAL] = "", "", str(int(notes[SERIAL]) - 1)
    return doc


def source_objects():
    """The verified source and its Secret, as kustomize builds them: it breaks a long base64 text into lines of 70."""
    built, = yaml.safe_load(read(f"{SOURCE_TREE}/kustomization.yaml"))["secretGenerator"]
    return [yaml.safe_load(read(f"{SOURCE_TREE}/source.yaml")), obj("Secret", "flux-system", built["name"], type="Opaque", data={
        name: re.sub(r"(.{70})(?=.)", r"\1\n", base64.b64encode(read(f"{SOURCE_TREE}/{name}").encode()).decode())
        for name in built["files"]})]


def plural(kind):
    kind = kind.lower()
    return kind[:-1] + "ies" if kind.endswith("y") else kind + "es" if kind.endswith("s") else kind + "s"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, binaries, work):
        etcd, peer, self.port = free_port(), free_port(), free_port()
        self.token = secrets.token_hex(16)
        (work / "tokens.csv").write_text(f'{self.token},measure,1,"system:masters"\n')
        subprocess.run(["openssl", "genrsa", "-out", str(work / "sa.key"), "2048"], check=True, capture_output=True)
        log = open(work / "log", "wb")
        self.processes = [subprocess.Popen(command, stdout=log, stderr=log) for command in (
            [str(binaries / "etcd"), "--data-dir", str(work / "etcd"), "--listen-client-urls", f"http://127.0.0.1:{etcd}",
             "--advertise-client-urls", f"http://127.0.0.1:{etcd}", "--listen-peer-urls", f"http://127.0.0.1:{peer}",
             "--unsafe-no-fsync"],
            [str(binaries / "kube-apiserver"), "--etcd-servers", f"http://127.0.0.1:{etcd}", "--bind-address", "127.0.0.1",
             "--advertise-address", "192.0.2.1",  # so that it also starts where there is no network
             "--secure-port", str(self.port), "--cert-dir", str(work / "certs"), "--service-cluster-ip-range", "10.96.0.0/16",
             "--service-account-issuer", "https://measure.invalid", "--service-account-key-file", str(work / "sa.key"),
             "--service-account-signing-key-file", str(work / "sa.key"), "--token-auth-file",
             str(work / "tokens.csv"), "--authorization-mode", "AlwaysAllow", "--disable-admission-plugins",
             "ServiceAccount"])]
        self.context = ssl._create_unverified_context()  # its own certificate, on this machine, for these minutes
        for _ in range(240):
            if any(p.poll() is not None for p in self.processes):
                break
            try:
                if self.call("GET", "/readyz")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.5)
        raise SystemExit("the API server did not start:\n" + (work / "log").read_text(errors="replace")[-3000:])

    def stop(self):
        for process in reversed(self.processes):
            process.terminate()
            process.wait(30)

    def call(self, method, path, body=None, user=None, groups=(), kind="application/json"):
        request = urllib.request.Request(f"https://127.0.0.1:{self.port}{path}", method=method,
                                         data=json.dumps(body, default=str).encode() if body is not None else None)
        request.add_header("Authorization", "Bearer " + self.token)
        request.add_header("Content-Type", kind)
        if user:
            request.add_header("Impersonate-User", user)
            for group in groups:
                request.add_header("Impersonate-Group", group)
        try:
            with urllib.request.urlopen(request, context=self.context, timeout=60) as answer:
                self.warnings = answer.headers.get_all("Warning") or []
                return answer.status, json.loads(answer.read() or b"null") if path != "/readyz" else ""
        except urllib.error.HTTPError as error:
            self.warnings, text = error.headers.get_all("Warning") or [], error.read().decode(errors="replace")
            try:
                return error.code, json.loads(text)
            except ValueError:
                return error.code, {"message": text}


def path_of(doc, name=True):
    version = doc["apiVersion"]
    base = f"/api/{version}" if doc["kind"] in CORE else f"/apis/{version}"
    if doc["kind"] not in CLUSTER:
        base += "/namespaces/" + doc["metadata"]["namespace"]
    return base + "/" + plural(doc["kind"]) + ("/" + doc["metadata"]["name"] if name else "")


def labelled(doc, unit, domain="kustomize", namespace="flux-system"):
    """The object as a Flux controller sends it: with the two labels of what applies it."""
    doc = copy.deepcopy(doc)
    doc["metadata"].setdefault("labels", {}).update({
        f"{domain}.toolkit.fluxcd.io/name": unit, f"{domain}.toolkit.fluxcd.io/namespace": namespace})
    return doc


def filled(node):
    """An address that kustomize writes from the site values is a placeholder in the file, and no address."""
    if isinstance(node, dict):
        return {k: "192.0.2.1/32" if k == "cidr" and v.startswith("UNSET") else filled(v) for k, v in node.items()}
    return [filled(v) for v in node] if isinstance(node, list) else node


def obj(kind, namespace, name, api="v1", **rest):
    return {"apiVersion": api, "kind": kind, "metadata": {"name": name, "namespace": namespace}, **rest}


def replica_set(deployment, name, image=None):
    """The ReplicaSet that the Deployment controller makes of it, or made of it when it had another image."""
    spec = {k: v for k, v in copy.deepcopy(deployment["spec"]).items() if k in ("replicas", "selector", "template")}
    if image:
        spec["template"]["spec"]["containers"][0]["image"] = image
    return obj("ReplicaSet", deployment["metadata"]["namespace"], name, "apps/v1", spec=spec)


class Measure:
    def __init__(self, server):
        self.server, self.wrong, self.count = server, 0, 0
        self.warning = {doc["spec"]["policyName"] for doc in every(guards.GUARDS, guards.AGENT_GUARDS, guards.ESTATE)
                        if doc["kind"] == "ValidatingAdmissionPolicyBinding" and "Deny" not in doc["spec"]["validationActions"]}

    def warns(self, guard):
        """Those of the named guards whose binding says `Warn` in place of `Deny`."""
        return self.warning.intersection((guard,) if isinstance(guard, str) else guard or ())

    def heard(self):
        """Those of the guards that only warn that the last answer has a warning of."""
        return self.warning.intersection(re.findall(r"ValidatingAdmissionPolicy '([a-z-]+)'", " ".join(getattr(self.server, "warnings", ()))))

    def expect(self, title, guard, answer, before=()):
        """`guard` None: admitted, and no guard warns of it, because that one would refuse it with `Deny`. Else refused by exactly that
        policy, or by one of a tuple: when two refuse, the API server names either. A guard that only warns refuses nothing. Alone it is
        named by a warning, and the write is admitted. In a tuple with others, one of those others has to refuse, and it warns besides.
        BEFORE: what `heard` said of an earlier answer that belongs to the same case."""
        status, body = answer
        named = {guard} if isinstance(guard, str) else set(guard or ())
        message = (body or {}).get("message", "") if isinstance(body, dict) else ""
        by, heard = re.findall(r"ValidatingAdmissionPolicy '([a-z-]+)'", message), self.heard() | set(before)
        there = status == 409 and body.get("reason") == "AlreadyExists"  # admitted, and an object of that name is there
        if status in (403, 422):
            good = bool(by) and by[0] in named - self.warning and heard >= named & self.warning
        elif guard is None:
            good = status < 300 and not heard
        else:
            good = named <= self.warning and heard >= named and (status < 300 or there)
        self.count += 1
        self.wrong += not good
        verdict = f"refused by {by[0]}" if by else "admitted" if status < 300 or there and heard else f"HTTP {status}"
        verdict += f", with the warning of {min(heard)}" if heard else ""
        print(f"{'PASS' if good else 'FAIL'} {title}: {verdict}" + ("" if good else f" ({message[:400]})"))

    def asked(self, title, answer):
        """Admitted, and the server goes no further here: whatever it says, no policy said it."""
        status, body = answer
        message = body.get("message", "") if isinstance(body, dict) else ""
        good = status not in (401, 403, 404, 422) and "ValidatingAdmissionPolicy" not in message and not self.heard()
        self.count += 1
        self.wrong += not good
        print(f"{'PASS' if good else 'FAIL'} {title}: " + (f"admitted, then HTTP {status}" if good else f"HTTP {status} ({message[:400]})"))

    def create(self, title, guard, doc, user, groups=()):
        """One that has to be refused is a dry run: admission is asked all the same, and nothing is left behind if it is not."""
        self.expect(title, guard, self.server.call("POST", path_of(doc, False) + ("?dryRun=All" if guard else ""), doc, user, groups))

    def patch(self, title, guard, doc, change, user):
        self.expect(title, guard, self.server.call("PATCH", path_of(doc) + ("?dryRun=All" if self.warns(guard) else ""), change, user,
                                                   kind="application/merge-patch+json"))

    def apply(self, title, guard, doc, user):
        """A server-side apply, which is how Flux brings an object that is there already."""
        self.expect(title, guard, self.server.call("PATCH", path_of(doc) + "?force=true&fieldManager=" + user.split(":")[-1], doc, user,
                                                   kind="application/apply-patch+yaml"))


def every(*files):
    return [doc for rel in files for doc in yaml.safe_load_all(read(rel)) if doc]


#: Fields that the server adds to a spec by itself: some of those in the definition that the chart of tofu-controller 0.17.0 brings.
DEFAULTS = {"Terraform": {"properties": {"spec": {
    "type": "object", "x-kubernetes-preserve-unknown-fields": True, "properties": {
        "alwaysCleanupRunnerPod": {"type": "boolean", "default": True}, "parallelism": {"type": "integer", "default": 0},
        "force": {"type": "boolean", "default": False}, "destroyResourcesOnDeletion": {"type": "boolean", "default": False},
        "retryStrategy": {"type": "string", "default": "StaticInterval"}}}}}}


def prepare(server, docs, units, before=()):
    """Namespaces with their committed labels, Flux's own definitions, and a permissive one for every other custom kind that is
    used. Then what was in the cluster BEFORE the guards came, and the guards."""
    custom = {("external-secrets.io/v1", "ClusterSecretStore"), (TERRAFORM, "Terraform"),
              *((doc["apiVersion"], doc["kind"]) for doc in (*of_others(), *READS_OURS.values()))}
    flux = [doc for doc in every(GOTK) if doc["kind"] == "CustomResourceDefinition"]
    for doc in flux:
        status, answer = server.call("POST", path_of(doc, False), doc)
        assert status == 201, answer
    for doc in [*docs, *units]:
        if "." in doc["apiVersion"] and "k8s.io" not in doc["apiVersion"]:
            custom.add((doc["apiVersion"], doc["kind"]))
    custom.add((CERT, "Certificate"))
    real = {(f"{doc['spec']['group']}/{version['name']}", doc["spec"]["names"]["kind"])
            for doc in flux for version in doc["spec"]["versions"]}
    for api, kind in sorted(custom - real):
        group, version = api.split("/")
        status, answer = server.call("POST", "/apis/apiextensions.k8s.io/v1/customresourcedefinitions", {
            "apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
            "metadata": {"name": f"{plural(kind)}.{group}"},
            "spec": {"group": group, "scope": "Cluster" if kind in CLUSTER else "Namespaced",
                     "names": {"kind": kind, "plural": plural(kind), "singular": kind.lower()},
                     "versions": [{"name": version, "served": True, "storage": True, "schema": {"openAPIV3Schema": {
                         "type": "object", "x-kubernetes-preserve-unknown-fields": True, **DEFAULTS.get(kind, {})}}}]}})
        assert status == 201, answer
    for api, kind in sorted(custom | real):
        for _ in range(100):
            if server.call("GET", f"/apis/{api}/{plural(kind)}")[0] == 200:
                break
            time.sleep(0.2)
    made = {doc["metadata"]["name"]: doc for doc in docs if doc["kind"] == "Namespace"}
    for name in dict.fromkeys((*guards.NAMESPACES, "flux-system", "external-secrets", "elsewhere", FIRST, "relay", "relay-0123abcd-control",
                               *sorted(doc["metadata"]["namespace"] for doc in of_others()))):
        doc = made.get(name, {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}})
        status, answer = server.call("POST", "/api/v1/namespaces", doc)
        assert status == 201, answer
    for doc in before:
        status, answer = server.call("POST", path_of(doc, False), doc)
        assert status == 201, answer
    for doc in [*every(FIRST_RULE, guards.GUARDS, guards.AGENT_GUARDS, guards.ESTATE), *(d for d in docs if d["kind"].startswith("ValidatingAdmission"))]:
        status, answer = server.call("POST", path_of(doc, False), doc)
        assert status == 201, answer
    # The last one that is made is the last one that the server knows.
    canary = obj("StatefulSet", VM, "canary", "apps/v1", spec={
        "serviceName": "x", "selector": {"matchLabels": {"a": "b"}}, "template": {
            "metadata": {"labels": {"a": "b"}}, "spec": {"containers": [{"name": "c", "image": "i"}]}}})
    for _ in range(120):  # a new policy takes some seconds to reach the server's own cache
        if server.call("POST", path_of(canary, False) + "?dryRun=All", canary)[0] in (403, 422):
            break
        time.sleep(0.5)
    time.sleep(3)


def pod_from(template, namespace, name):
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace,
                                                            "labels": template.get("metadata", {}).get("labels", {})},
            "spec": copy.deepcopy(template["spec"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--bin", required=True, type=pathlib.Path)
    binaries = parser.parse_args().bin.resolve()
    trees = {pathlib.PurePosixPath(tree).name: [filled(d) for d in documents(tree)] for tree in guards.TREES}
    units = [yaml.safe_load(path.read_text(encoding="utf-8"))
             for path in sorted((ROOT / "kubernetes/apps/clusters/ai").glob("relay-agent-*.yaml"))]
    docs = [doc for tree in trees.values() for doc in tree]
    report, = [d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "relay-agent-report"]
    old = replica_set(report, "relay-agent-report-old", "registry.invalid/report:old@sha256:" + "0" * 64)
    with tempfile.TemporaryDirectory() as work:
        server = Server(binaries, pathlib.Path(work))
        try:
            live = [doc for deployment, _, _ in trusted() for doc in (deployment, replica_set(deployment, deployment["metadata"]["name"] + "-old"))]
            last = replica_set(agent_objects()[-1], "relay-vm-agent-0", "registry.chifor.me/relay/vm-agent@sha256:" + "0" * 64)
            last["spec"]["template"]["spec"]["containers"][0]["args"] = ["/etc/relay-vm-agent/of-the-release-before.json"]
            prepare(server, docs, units, [old, last, STORE_BEFORE, marked("relay-agent-before"), *marked_units(), *live])
            measure = Measure(server)
            units_before(measure)
            approvals(measure)
            cases(measure, trees, units)
            agent_cases(measure, trees, last)
            marks(measure)
            unit_marks(measure, units)
            repaired(measure, units)
            roll_out(measure, old)
            without_label(measure, docs)
            accounts(measure)
            identities(measure)
            readers(measure)
            first_applier(measure)
        finally:
            server.stop()
    print(f"RESULT {measure.count} answers, {measure.wrong} not as expected")
    return 1 if measure.wrong else 0


def approvals(m):
    """The approval that a workspace's file holds, as Flux brings it: the workspace waits, its source has the pin of this tree, and then
    the file comes as it is. A tree without an approval has no case here. `cases` makes the objects anew. The workspaces of a namespace
    have one source, as in the cluster, and it stays until the last of them is through."""
    source, sources = yaml.safe_load(read(f"{IAC}/source/source.yaml")), {}
    source["spec"]["ref"]["commit"] = yaml.safe_load(read(f"{IAC}/site/site-values.yaml"))["data"]["plan_commit"]
    for rel, (unit, namespace) in WORKSPACES.items():
        waits, committed = workspace(rel), yaml.safe_load(read(f"{IAC}/{rel}"))
        if waits == committed:
            continue
        name = committed["metadata"]["name"]
        m.create(f"Flux makes {name} as it was before its approval", None, labelled(waits, unit), KUSTOMIZE)
        if namespace not in sources:
            sources[namespace] = {**source, "metadata": {**source["metadata"], "namespace": namespace}}
            m.create(f"Flux brings the source of {namespace} at the pin of this tree", None, labelled(sources[namespace], unit), KUSTOMIZE)
        # A new source takes a moment to reach the server's own cache, and this answer needs it.
        other = {"metadata": {"annotations": committed["metadata"]["annotations"]}, "spec": {"approvePlan": "plan-main-" + "0" * 10}}
        for _ in range(120):
            answer = m.server.call("PATCH", path_of(waits) + "?dryRun=All", other, KUSTOMIZE, kind="application/merge-patch+json")
            if answer[0] in (403, 422):
                break
            time.sleep(0.5)
        m.expect(f"Flux brings {name} the approval of a plan at another pin", PINNED, answer)
        m.apply(f"Flux brings {name} the approval that this tree holds", None, labelled(committed, unit), KUSTOMIZE)
        m.server.call("DELETE", path_of(waits))
    for doc in sources.values():
        m.server.call("DELETE", path_of(doc))


def cases(m, trees, units):
    mine = [(unit, doc) for unit, docs in trees.items() for doc in docs if doc["metadata"].get("namespace") in guards.NAMESPACES]
    found = {(doc["kind"], doc["metadata"]["namespace"], doc["metadata"]["name"]): doc for _, doc in mine}
    for unit in units:
        m.create(f"Flux applies the unit {unit['metadata']['name']}", None, labelled(unit, "flux-system"), KUSTOMIZE)
    for doc in source_objects():
        m.create(f"Flux applies the {doc['kind']} of the verified source", None, labelled(doc, "relay-agent-source"), KUSTOMIZE)
    for unit, doc in mine:
        where = f"{doc['kind']} {doc['metadata']['namespace']}/{doc['metadata']['name']}"
        m.create(f"Flux applies {where}", None, labelled(doc, unit), KUSTOMIZE)

    # What the controllers make of them.
    _, known = guards.table(read)
    for (kind, namespace, name), doc in found.items():
        if kind == "CronJob":
            job = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name + "-1", "namespace": namespace},
                   "spec": copy.deepcopy(doc["spec"]["jobTemplate"]["spec"])}
            m.create(f"the CronJob controller starts {namespace}/{name}", None, job, KUBE + "cronjob-controller")
            m.create(f"the Job controller starts a pod of {namespace}/{name}", None,
                     pod_from(job["spec"]["template"], namespace, name + "-1-x"), KUBE + "job-controller")
    gate, = [doc for (kind, namespace, _), doc in found.items() if (kind, namespace) == ("Job", GATE)]
    m.create("the Job controller starts the pod of the gate", None, pod_from(gate["spec"]["template"], GATE, "gate-x"),
             KUBE + "job-controller")
    report = found["Deployment", RELEASE, "relay-agent-report"]
    m.create("the Deployment controller makes a ReplicaSet", None, replica_set(report, "relay-agent-report-1"),
             KUBE + "deployment-controller")
    m.create("the ReplicaSet controller starts a pod", None, pod_from(report["spec"]["template"], RELEASE, "report-x"),
             KUBE + "replicaset-controller")
    restricted = {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}, "runAsNonRoot": True,
                  "seccompProfile": {"type": "RuntimeDefault"}}

    def pod(namespace, account, image, name="p"):
        return obj("Pod", namespace, name, spec={"serviceAccountName": account, "containers": [
            {"name": "c", "image": image, "securityContext": restricted}]})

    runner_image, controller_image = known[VM]["tf-runner"][0], known[VMC]["tofu-controller"][0]
    controller = "system:serviceaccount:{}:tofu-controller"
    runner = pod(VM, "tf-runner", runner_image, "relay-agent-template-tf-runner")
    m.create("the tofu-controller starts a runner of its pair", None, runner, controller.format(VMC))
    deployment = obj("Deployment", VMC, "tofu-controller", "apps/v1", spec={
        "selector": {"matchLabels": {"a": "b"}}, "template": {"metadata": {"labels": {"a": "b"}}, "spec": pod(
            VMC, "tofu-controller", controller_image)["spec"]}})
    m.create("Helm installs the controller", None, labelled(deployment, "tofu-controller", "helm", VMC), HELM)
    m.create("Helm makes the controller's service account", None,
             labelled(obj("ServiceAccount", VMC, "tofu-controller"), "tofu-controller", "helm", VMC), HELM)
    m.create("Helm records its release", None, obj("Secret", VMC, "sh.helm.release.v1.tofu-controller.v1",
                                                   type="helm.sh/release.v1", data={"release": "eA=="}), HELM)
    token = obj("Secret", VM, "relay-agent-iac-pve-vm", type="Opaque", data={"pve_api_token": "eA=="})
    m.create("External Secrets writes the token", None, token, ESO)
    m.create("the runner writes the state", None, obj("Secret", VM, "tfstate-default-relay-agent-pool"),
             f"system:serviceaccount:{VM}:tf-runner")
    m.create("the controller writes the runner's certificate", None, obj("Secret", VM, "terraform-runner.tls-1"),
             controller.format(VMC))
    m.create("cert-manager writes the report's certificate", None, obj("Secret", RELEASE, "relay-agent-report-tls"),
             "system:serviceaccount:cert-manager:cert-manager")
    m.create("Velero gives back the state", None, obj("Secret", SDN, "tfstate-default-relay-agent-sdn"),
             "system:serviceaccount:velero:velero-server")
    m.create("Kubernetes publishes its root CA", None, obj("ConfigMap", GATE, "kube-root-ca.crt", data={"ca.crt": "x"}),
             KUBE + "root-ca-cert-publisher")
    m.create("Kubernetes makes the default service account", None, obj("ServiceAccount", GATE, "default"),
             KUBE + "service-account-controller")
    result = found["ConfigMap", VM, "relay-agent-vm-image"]
    m.patch("a Job writes its result", None, result, {"data": {"result": "x"}},
            f"system:serviceaccount:{VM}:relay-agent-image-build")
    terraform = workspace("vm/terraform-pool.yaml")
    source = {**yaml.safe_load(read("kubernetes/apps/relay-agent-iac/source/source.yaml"))}
    source["metadata"] = {**source["metadata"], "namespace": VM}
    for title, ref in (("no pin, as before the first one", {"branch": "main", "commit": ""}), ("a branch alone", {"branch": "main"}),
                       ("a tag beside the pin", {"commit": PIN, "tag": "v1"})):
        m.create(f"Flux applies the modules' source with {title}", OBJECTS,
                 labelled({**source, "spec": {**source["spec"], "ref": ref}}, "relay-agent-iac-vm"), KUSTOMIZE)
    source["spec"]["ref"]["commit"] = PIN
    for doc in (terraform, source):
        m.create(f"Flux applies the {doc['kind']}", None, labelled(doc, "relay-agent-iac-vm"), KUSTOMIZE)
    m.patch("the controller sets its finalizer on it", None, terraform, {"metadata": {"finalizers": ["a.b/c"]}},
            controller.format(VMC))
    m.patch("the Job controller releases a pod it has counted", None, runner, {"metadata": {"finalizers": []}},
            KUBE + "job-controller")

    def mint(title, guard, namespace, account, user, groups=(), pod_name=None, seconds=600, audiences=()):
        spec = {"audiences": [*audiences], **({} if seconds is None else {"expirationSeconds": seconds})}
        if pod_name:
            uid = m.server.call("GET", f"/api/v1/namespaces/{namespace}/pods/{pod_name}")[1]["metadata"]["uid"]
            spec["boundObjectRef"] = {"apiVersion": "v1", "kind": "Pod", "name": pod_name, "uid": uid}
        m.expect(title, guard, m.server.call("POST", f"/api/v1/namespaces/{namespace}/serviceaccounts/{account}/token", {
            "apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": spec}, user, groups))

    node = ("system:node:worker-1", ("system:nodes",))
    mint("External Secrets mints for its own account", None, VM, "relay-agent-iac-vm-eso", ESO)
    mint("a kubelet mints for a pod", None, VM, "tf-runner", *node, pod_name="relay-agent-template-tf-runner")
    for account in BOOTSTRAP:
        mint(f"the operator mints ten minutes of {account}", None, LOGINS, account, *OPERATOR, audiences=[LOGINS])
        for title, seconds in (("eleven minutes", 660), ("an hour", 3600), ("no time", None)):
            mint(f"the operator asks for {title} of {account}", TOKENS, LOGINS, account, *OPERATOR, seconds=seconds, audiences=[LOGINS])
        for title, audiences in (("no audience", ()), ("the API server's", ["https://measure.invalid"]), ("another beside it", [LOGINS, "x"])):
            mint(f"the operator asks for {account} with {title}", TOKENS, LOGINS, account, *OPERATOR, audiences=audiences)
        for title, user, groups in (
                ("another cluster admin", OWNER, ("system:masters",)), ("somebody who is called admin", "admin", ("people",)),
                ("Flux", KUSTOMIZE, ()), ("External Secrets", ESO, ()), ("a kubelet", *node),
                ("the token controller", KUBE + "token-controller", ()),
                ("the other account", f"system:serviceaccount:{LOGINS}:{[n for n in BOOTSTRAP if n != account][0]}", ())):
            mint(f"{title} mints a token of {account}", TOKENS, LOGINS, account, user, groups, audiences=[LOGINS])
        known_image = known[RELEASE]["relay-agent-host-signer"][0]
        m.create(f"a pod as {account}, by the operator", WORKLOADS, pod(LOGINS, account, known_image), *OPERATOR)
        m.create(f"a pod as {account}, from Flux", WORKLOADS,
                 labelled(pod(LOGINS, account, known_image), "relay-agent-release"), KUSTOMIZE)
        m.create(f"a pod as {account}, from a Job", WORKLOADS, pod(LOGINS, account, known_image), KUBE + "job-controller")
    m.server.call("POST", f"/api/v1/namespaces/{LOGINS}/serviceaccounts", {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "default"}},
                  KUBE + "service-account-controller")
    mint("the operator mints a token of the namespace's default account", TOKENS, LOGINS, "default", *OPERATOR, audiences=[LOGINS])
    mint("the operator mints a runner's token", TOKENS, VM, "tf-runner", *OPERATOR)
    mint("the operator mints the signer's token", TOKENS, RELEASE, "relay-agent-host-signer", *OPERATOR)

    # What the guards are for. A manifest of another Flux unit, a person, another tenant.
    def cron(name="relay-agent-change-notice", account="relay-agent-change-notice", image=None):
        doc = copy.deepcopy(found["CronJob", VM, "relay-agent-change-notice"])
        doc["metadata"]["name"] = name
        spec = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        spec["serviceAccountName"] = account
        if image:
            spec["containers"][0]["image"] = image
        return doc

    foreign = {"unit": "platform-app"}
    m.create("another Flux unit brings a CronJob", WORKLOADS, labelled(cron("mine"), **foreign), KUSTOMIZE)
    m.create("Flux brings an object that no unit applied", WORKLOADS, cron("mine"), KUSTOMIZE)
    m.create("our own unit brings an unknown CronJob", WORKLOADS, labelled(cron("mine"), "relay-agent-jobs"), KUSTOMIZE)
    m.server.call("DELETE", path_of(cron()))
    m.create("a known name with another account", WORKLOADS, labelled(cron(account="tf-runner"), "relay-agent-jobs"), KUSTOMIZE)
    m.create("a known name with another image", WORKLOADS, labelled(cron(image="docker.io/library/alpine:3"), "relay-agent-jobs"),
             KUSTOMIZE)
    other = copy.deepcopy(gate)
    for run in ("another", guards.GATE_JOB.rpartition("-")[2]):  # the second is the name in the file, and right while no run is named
        other["metadata"]["name"] = f"{guards.GATE_JOB.rpartition('-')[0]}-{run}"
        if other["metadata"]["name"] != gate["metadata"]["name"]:
            m.create(f"the gate's Job with the run {run}", WORKLOADS, labelled(other, "relay-agent-jobs"), KUSTOMIZE)
    other = copy.deepcopy(gate)
    other["spec"]["template"]["spec"]["containers"][0]["image"] = "docker.io/library/alpine:3"
    m.create("the gate's Job with another image", WORKLOADS, labelled(other, "relay-agent-jobs"), KUSTOMIZE)
    m.create("a known CronJob, from a person", WORKLOADS, cron(), OWNER)
    m.create("a known CronJob, from the unit that owns it", None, labelled(cron(), "relay-agent-jobs"), KUSTOMIZE)
    m.patch("a person changes its command", WORKLOADS, cron(), {"spec": {"jobTemplate": {"spec": {"template": {"spec": {
        "containers": [{**found["CronJob", VM, "relay-agent-change-notice"]["spec"]["jobTemplate"]["spec"]["template"]["spec"][
            "containers"][0], "command": ["sh"]}]}}}}}}, OWNER)
    m.create("a pod by hand", WORKLOADS, pod(VM, "tf-runner", runner_image), OWNER)
    m.create("a pod from another Flux unit", WORKLOADS, labelled(pod(VM, "tf-runner", runner_image), **foreign), KUSTOMIZE)
    m.create("a runner from the other pair's controller", WORKLOADS, pod(VM, "tf-runner", runner_image),
             controller.format("relay-agent-sdn-controller"))
    m.create("a runner with another image", WORKLOADS, pod(VM, "tf-runner", "docker.io/library/alpine:3"), controller.format(VMC))
    m.create("the controller starts a pod as a Job's account", WORKLOADS,
             pod(VM, "relay-agent-change-notice", known[VM]["relay-agent-change-notice"][0]), controller.format(VMC))
    m.create("a Job's pod as the runner", WORKLOADS, pod(VM, "tf-runner", runner_image), KUBE + "job-controller")
    m.create("another Helm release brings a Deployment", WORKLOADS,
             labelled({**deployment, "metadata": {"name": "x", "namespace": VMC}}, "x", "helm", "elsewhere"), HELM)
    m.create("a release of the same name from another namespace", WORKLOADS,
             labelled({**deployment, "metadata": {"name": "tofu-controller", "namespace": "relay-agent-sdn-controller"}},
                      "tofu-controller", "helm", "elsewhere"), HELM)
    for kind in ("StatefulSet", "DaemonSet"):
        spec = {"selector": {"matchLabels": {"a": "b"}}, "template": {"metadata": {"labels": {"a": "b"}},
                                                                      "spec": pod(VM, "tf-runner", runner_image)["spec"]}}
        m.create(f"a {kind}", NEVER, labelled(obj(kind, VM, "x", "apps/v1", spec=spec), "relay-agent-jobs"), KUSTOMIZE)
    m.expect("exec into a runner", NEVER, m.server.call(
        "POST", f"/api/v1/namespaces/{VM}/pods/relay-agent-template-tf-runner/exec?command=sh&stdout=true", user=OWNER))
    m.expect("a debug container in a runner", NEVER, m.server.call(
        "PATCH", f"/api/v1/namespaces/{VM}/pods/relay-agent-template-tf-runner/ephemeralcontainers",
        {"spec": {"ephemeralContainers": [{"name": "d", "image": "x", "securityContext": restricted}]}}, OWNER, kind="application/strategic-merge-patch+json"))
    binding = obj("RoleBinding", VM, "x", "rbac.authorization.k8s.io/v1", subjects=[
        {"kind": "ServiceAccount", "name": "default", "namespace": "elsewhere"}],
        roleRef={"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "tf-runner"})
    policy = obj("NetworkPolicy", VM, "x", "networking.k8s.io/v1", spec={"podSelector": {}, "egress": [{}],
                                                                         "policyTypes": ["Egress"]})
    external = found["ExternalSecret", VM, "relay-agent-iac-pve-vm"]
    for doc in (binding, policy, {**external, "metadata": {"name": "x", "namespace": VM}},
                {**found["SecretStore", VM, "relay-agent-iac-store"], "metadata": {"name": "x", "namespace": VM}},
                obj("ConfigMap", VM, "x"), obj("ServiceAccount", VM, "x"), {**terraform, "metadata": {
                    **terraform["metadata"], "name": "x"}},  # all of it as committed: only its author is wrong
                obj("CiliumNetworkPolicy", VM, "x", "cilium.io/v2", spec={}),
                obj("Kustomization", VM, "x", "kustomize.toolkit.fluxcd.io/v1", spec=units[0]["spec"])):
        m.create(f"another Flux unit brings a {doc['kind']}", OBJECTS, labelled(doc, **foreign), KUSTOMIZE)
        m.create(f"a person brings a {doc['kind']}", OBJECTS, doc, OWNER)
    m.patch("another Flux unit takes over a script", OBJECTS, found["ConfigMap", VM, "relay-agent-jobs-config"],
            {"metadata": {"labels": labelled(policy, **foreign)["metadata"]["labels"]}}, KUSTOMIZE)
    # ADR 0052, condition 7: only a commit decides an apply, whoever else is cluster admin, and never "auto".
    spec_hash, another = terraform["metadata"]["annotations"]["relay-agent-iac/spec-sha256"], "1" * 64
    serial = "relay-agent-iac/approval-serial"
    first = int(terraform["metadata"]["annotations"][serial])

    def step(number, approve=True, committed=spec_hash, **spec):
        """The merge of an approval, or of a clearing, with this serial. COMMITTED is the hash of the spec and the pin on main,
        SPEC what the same merge changes besides."""
        return {"metadata": {"annotations": {"relay-agent-iac/approved-spec-sha256": committed if approve else "",
                                             "relay-agent-iac/spec-sha256": committed, serial: str(number)}},
                "spec": {"approvePlan": "plan-main-0123456789" if approve else "", **spec}}

    approval = step(first + 1)
    m.patch("a person approves a plan", OBJECTS, terraform, approval, OWNER)
    m.patch("the controller approves its own plan", OBJECTS, terraform, approval, controller.format(VMC))
    for change in ({"path": "./x"}, {"sourceRef": {"kind": "GitRepository", "name": "x"}}, {"suspend": True},
                   {"runnerPodTemplate": {"spec": {"image": "x"}}}):
        m.patch(f"a person changes the {next(iter(change))} of a workspace", OBJECTS, terraform, {"spec": change}, OWNER)
    m.patch("a person moves the pin", OBJECTS, source, {"spec": {"ref": {"commit": "0" * 40}}}, OWNER)
    m.patch("a person asks for another plan", None, terraform, {"metadata": {"annotations": {"a": "b"}}}, OWNER)
    m.patch("Flux brings `auto`", APPROVAL, terraform, {**approval, "spec": {"approvePlan": "auto"}}, KUSTOMIZE)
    m.patch("Flux brings an approval of another spec", APPROVAL, terraform, {**approval, "metadata": {"annotations": {
        "relay-agent-iac/approved-spec-sha256": "0" * 64}}}, KUSTOMIZE)
    m.patch("Flux brings an approval without a new serial", APPROVAL, terraform, step(first), KUSTOMIZE)
    for field in ("force", "destroyResourcesOnDeletion"):  # the controller asks for no approval then
        m.patch(f"Flux brings `{field}`", APPROVAL, terraform, {"spec": {field: True}}, KUSTOMIZE)
    # Every number is right in these two. Nobody can have read a plan of what the cluster did not have yet.
    m.patch("Flux brings a new spec and its approval in one step", APPROVAL, terraform, step(first + 1, committed=another, interval="7h"), KUSTOMIZE)
    m.patch("Flux brings a moved pin and its approval in one step", APPROVAL, terraform, step(first + 1, committed=another), KUSTOMIZE)
    m.patch("Flux brings an approval at a pin that its source does not have", PINNED, terraform, {
        **step(first + 1), "spec": {"approvePlan": "plan-main-9876543210"}}, KUSTOMIZE)
    early = workspace("sdn/terraform-sdn.yaml")
    m.create("Flux applies a workspace before its source", None, labelled(early, "relay-agent-iac-sdn"), KUSTOMIZE)
    m.server.call("DELETE", path_of(early))
    m.patch("Flux brings a commit's approval", None, terraform, approval, KUSTOMIZE)
    m.patch("Flux brings the same commit again", None, terraform, approval, KUSTOMIZE)
    whole = {**terraform, "metadata": {**terraform["metadata"], "annotations": {**terraform["metadata"]["annotations"], **approval["metadata"]["annotations"]}},
             "spec": {**terraform["spec"], **approval["spec"]}}
    m.apply("Flux applies the whole object with that approval, without the fields that the server added", None, labelled(whole, "relay-agent-iac-vm"), KUSTOMIZE)
    m.patch("the controller sets another finalizer while the approval stands", None, terraform,
            {"metadata": {"finalizers": ["a.b/c", "a.b/d"]}}, controller.format(VMC))
    for title, change in (("changes", {"interval": "7h"}), ("gets one more field", {"destroy": True}), ("loses a field", {"dependsOn": None})):
        m.patch(f"the spec {title} under the approval, and its annotation stays", APPROVAL, terraform, {"spec": change}, KUSTOMIZE)
    m.patch("Flux clears it without a new serial", APPROVAL, terraform, step(first + 1, False), KUSTOMIZE)
    m.patch("Flux clears it, and brings a new spec with that", None, terraform, step(first + 2, False, another, interval="7h"), KUSTOMIZE)
    # The mirror is moved back to an older commit of main, whose signature is as good as ever.
    m.patch("the used approval comes back with an older commit", APPROVAL, terraform, approval, KUSTOMIZE)
    m.patch("a still older commit, without an approval", APPROVAL, terraform, step(first, False), KUSTOMIZE)
    m.patch("a commit that has lost the serial", APPROVAL, terraform, {"metadata": {"annotations": {serial: None}}}, KUSTOMIZE)
    m.patch("Flux brings the approval of the new spec", None, terraform, step(first + 3, committed=another), KUSTOMIZE)
    made = {**terraform, "metadata": {**terraform["metadata"], "name": "relay-agent-again", "annotations": {
        **terraform["metadata"]["annotations"], **approval["metadata"]["annotations"]}},
        "spec": {**terraform["spec"], **approval["spec"]}}
    m.create("a workspace is made again from a commit that approves", APPROVAL, labelled(made, "relay-agent-iac-vm"), KUSTOMIZE)
    m.create("a Secret from our own unit", OBJECTS, labelled(obj("Secret", VM, "x"), "relay-agent-jobs"), KUSTOMIZE)
    m.create("a Secret from a person", OBJECTS, obj("Secret", VM, "x"), OWNER)
    legacy = obj("Secret", GATE, "x", type="kubernetes.io/service-account-token")
    legacy["metadata"]["annotations"] = {"kubernetes.io/service-account.name": "relay-agent-gate-r1"}
    m.create("a Secret that holds an account's token", OBJECTS, legacy, ESO)
    m.create("Velero gives back something else", OBJECTS, obj("Secret", VM, "x"), "system:serviceaccount:velero:velero-server")
    mint("a person mints a runner's token", TOKENS, VM, "tf-runner", OWNER)
    mint("Flux mints a signer's token", TOKENS, RELEASE, "relay-agent-host-signer", KUSTOMIZE)
    mint("External Secrets mints a runner's token", TOKENS, VM, "tf-runner", ESO)
    mint("a kubelet mints without a pod", TOKENS, VM, "tf-runner", *node)
    cluster_stores(m)

    unit = next(u for u in units if u["metadata"]["name"] == "relay-agent-jobs")
    other = {**unit, "metadata": {"name": "x", "namespace": "elsewhere"}}
    m.create("a unit of somebody else", None, labelled(other, "platform"), KUSTOMIZE)
    m.patch("Flux changes that unit", None, other, {"spec": {"patches": [{"patch": "[]", "target": {"kind": "Deployment"}}]}}, KUSTOMIZE)
    m.patch("a person changes that unit", None, other, {"spec": {"timeout": "12m"}}, OWNER)
    m.patch("the recovery job of another tenant suspends its unit", None, other, {"spec": {"suspend": True}},
            "system:serviceaccount:trueswarm:trueswarm-recovery")
    m.create("a unit that forges the owner label", UNITS, labelled({**other, "metadata": {"name": "y", "namespace": "elsewhere"},
             "spec": {**unit["spec"], "commonMetadata": {"labels": {"kustomize.toolkit.fluxcd.io/name": "relay-agent-iac"}}}},
             "platform"), KUSTOMIZE)
    m.create("a unit with labels of its own", None, labelled({**other, "metadata": {"name": "z", "namespace": "elsewhere"},
             "spec": {**unit["spec"], "commonMetadata": {"labels": {"a": "b"}}}}, "platform"), KUSTOMIZE)
    m.patch("another unit takes over ours", UNITS, unit, {"metadata": {"labels": {"kustomize.toolkit.fluxcd.io/name": "platform"}}},
            KUSTOMIZE)
    m.patch("a person points our unit elsewhere", UNITS, unit, {"spec": {"path": "./x"}}, OWNER)
    m.patch("a person asks our unit to reconcile", None, unit, {"metadata": {"annotations": {"a": "b"}}}, OWNER)
    m.patch("Flux sets its finalizer on our unit", None, unit, {"metadata": {"finalizers": ["finalizers.fluxcd.io"]}}, KUSTOMIZE)
    m.patch("a commit resumes our unit", None, unit, {"spec": {"suspend": False}}, KUSTOMIZE)
    m.patch("a person suspends our unit", None, unit, {"spec": {"suspend": True}}, OWNER)
    m.patch("a person resumes our unit", UNITS, unit, {"spec": {"suspend": False}}, OWNER)
    for name in ("tofu-controller", "tofu-controller-proof"):
        applier = yaml.safe_load((ROOT / f"kubernetes/apps/clusters/ai/{name}.yaml").read_text(encoding="utf-8"))
        applier["spec"]["suspend"] = True  # as it ships, whatever has been merged since
        m.create(f"Flux brings {name}", None, labelled(applier, "flux-system"), KUSTOMIZE)
        m.patch(f"a person resumes {name}", UNITS, applier, {"spec": {"suspend": False}}, OWNER)
        m.patch(f"a commit resumes {name}", None, applier, {"spec": {"suspend": False}}, KUSTOMIZE)
        m.patch(f"a person suspends {name}", None, applier, {"spec": {"suspend": True}}, OWNER)
    # The units' own files come through `flux-system`, which verifies nothing (ADR 0052, condition 8).
    patches = [{"patch": "[]", "target": {"kind": "Terraform"}}]
    for title, change in {
            "the source without a check": {"sourceRef": {"name": "flux-system"}},
            "the same source, from another namespace": {"sourceRef": {"namespace": "elsewhere"}},
            "a tree that is not ours": {"path": "./kubernetes/apps/apps"},
            "a way out of our trees": {"path": "./kubernetes/apps/relay-agent-iac/../apps"},
            "a patch": {"patches": patches}, "a component": {"components": ["../x"]},
            "a substitution": {"postBuild": {"substitute": {"a": "b"}}}, "another namespace": {"targetNamespace": "elsewhere"},
            "another image": {"images": [{"name": "a", "newName": "b"}]}, "another name": {"namePrefix": "x-"},
            "another identity": {"serviceAccountName": "x"}, "`force: true`": {"force": True},
            "another cluster": {"kubeConfig": {"secretRef": {"name": "x"}}}}.items():
        m.patch(f"an unsigned commit gives our unit {title}", UNITS, unit, {"spec": change}, KUSTOMIZE)
    m.patch("a commit moves our unit to its teardown tree", None, unit,
            {"spec": {"path": "./kubernetes/apps/relay-agent-iac/teardown/vm"}}, KUSTOMIZE)
    bringer = next(u for u in units if u["metadata"]["name"] == "relay-agent-source")
    m.patch("the unit of the source reads another tree", UNITS, bringer, {"spec": {"path": "./x"}}, KUSTOMIZE)
    m.patch("the unit of the source reads the source", UNITS, bringer, {"spec": {"sourceRef": {"name": "relay-agent-verified"}}},
            KUSTOMIZE)
    trusted, key = source_objects()
    for title, change in {
            "another address": {"url": "https://example.invalid/x.git"}, "another branch": {"ref": {"branch": "x"}},
            "a commit instead": {"ref": {"commit": PIN}}, "no check": {"verify": None}, "another key": {"verify": {"secretRef": {"name": "x"}}},
            "a check of the tag": {"verify": {"mode": "Tag"}}, "something laid over it": {"include": [{"repository": {"name": "x"}}]},
            "files left out": {"ignore": "x"}}.items():
        for who, user in (("an unsigned commit", KUSTOMIZE), ("a person", OWNER)):
            m.patch(f"{who} gives the verified source {title}", SOURCE, trusted, {"spec": change}, user)
    m.patch("a person asks the source to look again", None, trusted, {"metadata": {"annotations": {"a": "b"}}}, OWNER)
    m.patch("a person stops the source", None, trusted, {"spec": {"suspend": True}}, OWNER)
    goes_on(m, "Flux writes back what the source's file says about `suspend`", trusted, "relay-agent-source")
    other_key = {"data": {"forge.asc": base64.b64encode(b"another key").decode()}}
    for who, user in (("an unsigned commit", KUSTOMIZE), ("a person", OWNER)):
        m.patch(f"{who} replaces the forge's key", SOURCE, key, other_key, user)
        m.patch(f"{who} adds a key to the forge's", SOURCE, key, {"data": {"second.asc": "eA=="}}, user)
    m.server.call("DELETE", path_of(key))
    m.create("another key where there is none", SOURCE, {**key, **other_key}, KUSTOMIZE)
    m.create("the forge's key again", None, key, KUSTOMIZE)
    m.create("another Secret beside it", None, obj("Secret", "flux-system", "x"), KUSTOMIZE)
    m.create("a Secret of that name elsewhere", None, {**key, "metadata": {"name": key["metadata"]["name"], "namespace": "elsewhere"},
                                                       **other_key}, KUSTOMIZE)
    m.create("everything stays as it was elsewhere", None, labelled(obj("ConfigMap", "elsewhere", "x"), "platform"), OWNER)


def agent_objects():
    """What Relay's installer applies, in the order in which it does. Typed from v0.31.5: deploy/vm-agent/manifests/, and what
    scripts/vm-agent-site-bundle.ts and vm-agent-install.ts make of it. The addresses are the site's. Before a rule of vm-agent.yaml says `Deny`,
    they are compared with what the installer renders by itself."""
    named = {"app.kubernetes.io/name": AGENT, "app.kubernetes.io/part-of": "relay"}
    who = [{"kind": "ServiceAccount", "name": AGENT, "namespace": AGENT}]
    uid, control = f"relay-vm-agent-{AGENT}-cluster-uid", "relay-89abcdef-control"
    of_rbac, no_backup = "rbac.authorization.k8s.io", {**named, "velero.io/exclude-from-backup": "true"}
    held = {"installation-key": ("relay-vm-agent-installation-key-0123456789ab", "installation.pem"),
            "proxmox-token": ("relay-vm-agent-proxmox-token", "token"), "fleet-tls": ("relay-vm-agent-fleet-tls", "tls.crt", "tls.key"),
            "liveness-key": ("relay-vm-agent-liveness-key", "liveness.pem"), "enrollment-token": ("relay-vm-agent-enrollment-token", "token")}
    maps = {"proxmox-ca": ("relay-vm-agent-proxmox-ca", "ca.crt"), "hub-client-ca": ("relay-vm-agent-hub-client-ca", "ca.crt"),
            "fleet-policy": ("relay-vm-agent-fleet-policy", "policy.json")}
    config = "relay-vm-agent-config-5tm4gc4m6m"

    def volume(name, kind, key, mode, source, *files):
        return {"name": name, kind: {key: source, "defaultMode": mode, "optional": False, "items": [{"key": file, "path": file} for file in files]}}

    def opens(name, types, **rules):
        return obj("NetworkPolicy", AGENT, f"relay-vm-agent-{name}", NETWORK, spec={
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": AGENT}}, "policyTypes": types, **rules})

    def pods(namespace, **labels):
        return [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": namespace}}, "podSelector": {"matchLabels": labels}}]

    def ports(protocol, *numbers):
        return [{"protocol": protocol, "port": number} for number in numbers]

    ways = guards.ways_out(read)
    deployment = obj("Deployment", AGENT, AGENT, "apps/v1", spec={
        "replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": {"app.kubernetes.io/name": AGENT}},
        "template": {"metadata": {"labels": named, "annotations": {"relay.vm-agent/read-at-start": "0" * 64}}, "spec": {
            "serviceAccountName": AGENT, "automountServiceAccountToken": False, "enableServiceLinks": False, "hostNetwork": False,
            "hostPID": False, "hostIPC": False, "terminationGracePeriodSeconds": 30,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65532, "fsGroup": 65532,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "volumes": [
                {"name": "config", "configMap": {"name": config, "defaultMode": 292, "optional": False}},
                {"name": "kubernetes", "projected": {"sources": [
                    {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}},
                    {"configMap": {"name": "kube-root-ca.crt", "items": [{"key": "ca.crt", "path": "ca.crt"}]}}]}},
                *(volume(name, "secret", "secretName", 256, *rest) for name, rest in held.items()),
                *(volume(name, "configMap", "name", 292, *rest) for name, rest in maps.items()),
                {"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "16Mi"}}],
            "containers": [{
                "name": guards.AGENT["container"], "image": guards.release_images(read)[0], "imagePullPolicy": "IfNotPresent",
                "args": guards.AGENT["args"],
                "ports": [{"name": name, "containerPort": port, "protocol": "TCP"} for name, port in (("binding", 8443), ("liveness", 8444))],
                "readinessProbe": {"tcpSocket": {"port": 8443}, "periodSeconds": 5, "timeoutSeconds": 2, "failureThreshold": 2},
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "privileged": False,
                                    "capabilities": {"drop": ["ALL"]}},
                "resources": {"requests": {"cpu": "100m", "memory": "192Mi", "ephemeral-storage": "32Mi"},
                              "limits": {"cpu": "500m", "memory": "384Mi", "ephemeral-storage": "64Mi"}},
                "volumeMounts": [{"name": name, "mountPath": path, **({} if name == "tmp" else {"readOnly": True})}
                                 for name, path in (mount.split(" ") for mount in guards.AGENT["mounts"])]}]}}})
    objects = [
        *(obj("Secret", AGENT, held[name][0], type="Opaque", data={held[name][1]: "eA=="}, **({} if name == "enrollment-token" else {"immutable": True}))
          for name in ("installation-key", "liveness-key", "enrollment-token")),
        *(obj("ConfigMap", AGENT, name, data={"x": "y"}) for name in (
            maps["proxmox-ca"][0], maps["hub-client-ca"][0], "relay-vm-site-approval-request", "relay-vm-agent-install-state")),
        obj("ConfigMap", "relay", "relay-vm-site-binding", data={"site.json": "{}", "binding.json": "{}"}),
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": control, "labels": {**named, LEVEL: "restricted"}}},
        obj("RoleBinding", control, "relay-vm-agent-control", RBAC, subjects=who,
            roleRef={"apiGroup": of_rbac, "kind": "ClusterRole", "name": "relay-vm-agent-control"}),
        {"apiVersion": RBAC, "kind": "ClusterRole", "metadata": {"name": uid, "labels": named}, "rules": [
            {"apiGroups": [""], "resources": ["namespaces"], "resourceNames": ["kube-system"], "verbs": ["get"]}]},
        {"apiVersion": RBAC, "kind": "ClusterRoleBinding", "metadata": {"name": uid, "labels": named}, "subjects": who,
         "roleRef": {"apiGroup": of_rbac, "kind": "ClusterRole", "name": uid}},
        obj("Certificate", AGENT, "relay-vm-agent-fleet-tls", CERT, spec={
            "secretName": "relay-vm-agent-fleet-tls", "secretTemplate": {"labels": {"velero.io/exclude-from-backup": "true"}},
            "duration": "2160h", "renewBefore": "720h", "privateKey": {"algorithm": "ECDSA", "size": 256, "rotationPolicy": "Always"},
            "usages": ["server auth"], "dnsNames": [f"relay-vm-agent.{AGENT}.svc.cluster.local"], "ipAddresses": [],
            "issuerRef": {"group": "cert-manager.io", "kind": "ClusterIssuer", "name": "ailab-ca"}}),
        opens("default-deny", ["Ingress", "Egress"], ingress=[], egress=[]),
        opens("ingress-hub", ["Ingress"], ingress=[{"from": pods("relay", app="relay"), "ports": ports("TCP", 8443, 8444)}]),
        opens("egress-dns", ["Egress"], egress=[{"to": pods("kube-system", **{"k8s-app": "kube-dns"}), "ports": ports("UDP", 53) + ports("TCP", 53)}]),
        *(opens(name, ["Egress"], egress=ways[f"relay-vm-agent-{name}"]) for name in ("egress-kubernetes-api", "egress-hub", "egress-proxmox")),
        obj("ServiceAccount", AGENT, AGENT, automountServiceAccountToken=False),
        obj("Service", AGENT, AGENT, spec={"type": "ClusterIP", "selector": {"app.kubernetes.io/name": AGENT}, "ports": [
            {"name": name, "protocol": "TCP", "port": port, "targetPort": port} for name, port in (("binding", 8443), ("liveness", 8444))]}),
        obj("ConfigMap", AGENT, config, data={"config.json": "{}", "issuer.json": "{}", "policy-owner.pem": "x"}),
        deployment]
    of_network = {**named, "relay.vm-agent/stage": "network"}
    for doc in objects:
        if doc["metadata"]["name"] not in (config, "relay-vm-site-binding"):  # kustomize makes these two, and gives them no label
            doc["metadata"].setdefault("labels", no_backup if doc["kind"] == "Secret" else of_network if doc["kind"] == "NetworkPolicy" else named)
    return objects


def changed(doc, change):
    """DOC with CHANGE merged into it: a list or a word is replaced, a member that is None goes."""
    doc = copy.deepcopy(doc)
    for key, value in change.items():
        if isinstance(value, dict) and isinstance(doc.get(key), dict):
            doc[key] = changed(doc[key], value)
        elif value is None:
            doc.pop(key, None)
        else:
            doc[key] = value
    return doc


def agent_cases(m, trees, last):
    found = {(d["kind"], d["metadata"]["name"]): d for d in trees["relay-agent-runtime"]}
    objects = agent_objects()
    made = {(d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]): d for d in objects}
    unit, controllers = "relay-agent-runtime", (KUBE + "deployment-controller", KUBE + "replicaset-controller")
    scripts = obj("ConfigMap", AGENT, "relay-vm-agent-runtime-scripts-k7t2f9hm5c", data={"a.py": "x"})
    m.create("Flux applies the generated ConfigMap of the scripts", None, labelled(scripts, unit), KUSTOMIZE)
    if ("ConfigMap", "relay-vm-agent-fleet-policy") not in found:  # with one it is in the tree, and made already
        m.create("Flux applies the signed fleet policy", None, labelled(obj("ConfigMap", AGENT, "relay-vm-agent-fleet-policy"), unit), KUSTOMIZE)
    m.create("Kubernetes publishes its root CA for the VM agent", None, obj("ConfigMap", AGENT, "kube-root-ca.crt"), KUBE + "root-ca-cert-publisher")
    job = found["Job", guards.INSTALL_JOB]
    m.create("the Job controller starts the installer", None, pod_from(job["spec"]["template"], AGENT, "install-x"), KUBE + "job-controller")
    for doc in objects:
        m.create(f"the installer makes {doc['kind']} {doc['metadata']['name']}", None, doc, INSTALLER)
    namespace = found["Namespace", AGENT]
    m.patch("the installer changes its own namespace", INSTALLERS, namespace, {"metadata": {"annotations": {"a": "b"}}}, INSTALLER)
    m.patch("Flux applies that namespace again", None, namespace, labelled(namespace, unit), KUSTOMIZE)
    m.patch("the installer replaces the enrolment token", None, made["Secret", AGENT, "relay-vm-agent-enrollment-token"], {"data": {"x": "eQ=="}}, INSTALLER)
    m.create("External Secrets writes the VM agent's token", None, obj("Secret", AGENT, "relay-vm-agent-proxmox-token"), ESO)
    generated = obj("Secret", AGENT, "", type="Opaque")
    generated["metadata"] = {"generateName": "relay-vm-agent-fleet-tls-", "namespace": AGENT}
    m.create("cert-manager writes the next private key", None, generated, "system:serviceaccount:cert-manager:cert-manager")
    m.create("cert-manager writes the VM agent's certificate", None, obj("Secret", AGENT, "relay-vm-agent-fleet-tls"),
             "system:serviceaccount:cert-manager:cert-manager")
    deployment = made["Deployment", AGENT, AGENT]
    template = deployment["spec"]["template"]
    replica = obj("ReplicaSet", AGENT, "relay-vm-agent-1", "apps/v1", spec={"selector": deployment["spec"]["selector"], "template": template})
    m.create("the Deployment controller makes the agent's ReplicaSet", None, replica, controllers[0])
    m.create("the ReplicaSet controller starts the agent", None, pod_from(template, AGENT, "agent-x"), controllers[1])
    m.patch("the Deployment controller notes the revision", None, deployment, {"metadata": {"annotations": {"r": "1"}}}, controllers[0])

    # A release can change the shape of the pod. The ReplicaSet of the one before has to go to zero first (`Recreate`).
    m.patch("a person scales the agent of the release before", (WORKLOADS, AGENTS), last, {"spec": {"replicas": 2}}, OWNER)
    m.patch("the Deployment controller changes its pod as it scales it", AGENTS, last, {"spec": {"replicas": 0, "template": {
        "spec": {"containers": [{**last["spec"]["template"]["spec"]["containers"][0], "command": ["sh"]}]}}}}, controllers[0])
    m.patch("the Deployment controller scales the agent of the release before down", None, last, {"spec": {"replicas": 0}}, controllers[0])

    def agent(name="x", pod=None, container=None, **spec):
        """The agent's Deployment with one thing changed."""
        doc = changed(deployment, {"metadata": {"name": name}, "spec": {"template": {"spec": pod or {}}, **spec}})
        if container:
            doc["spec"]["template"]["spec"]["containers"] = [changed(deployment["spec"]["template"]["spec"]["containers"][0], container)]
        return doc

    m.server.call("DELETE", path_of(deployment))
    older = agent(AGENT, container={"image": "registry.chifor.me/relay/vm-agent@sha256:" + "1" * 64})
    m.create("the agent of the release before comes back after a drain", None, pod_from(older["spec"]["template"], AGENT, "agent-old"), controllers[1])
    m.create("the installer makes an agent of another release", WORKLOADS, older, INSTALLER)
    other = pod_from(agent(container={"image": "docker.io/library/alpine:3"})["spec"]["template"], AGENT, "agent-alpine")
    m.create("a pod of the agent with another image", WORKLOADS, other, controllers[1])
    m.create("the installer makes a second Deployment", (WORKLOADS, AGENTS), agent("second"), INSTALLER)
    m.create("a person makes the agent", (WORKLOADS, AGENTS), agent(AGENT), OWNER)
    m.create("Flux brings the agent, from the unit that brings its installer", AGENTS, labelled(agent(AGENT), unit), KUSTOMIZE)
    m.create("another Flux unit brings the agent", (WORKLOADS, AGENTS), labelled(agent(AGENT), "platform-app"), KUSTOMIZE)
    held = guards.AGENT["mounts"]
    mounts = [dict(zip(("name", "mountPath"), mount.split(" "))) for mount in held]
    for title, change in {
            "a command of its own": {"command": ["sh", "-c", "cat /run/relay/proxmox/token"]},
            "another configuration file": {"args": ["/tmp/config.json"]},
            "a ConfigMap over its program": {"volumeMounts": [*mounts, {"name": "config", "mountPath": "/app/dist"}]},
            "a variable for its runtime": {"env": [{"name": "NODE_OPTIONS", "value": "--require=/etc/relay-vm-agent/x.js"}]},
            "a hook": {"lifecycle": {"postStart": {"exec": {"command": ["sh"]}}}},
            "one file of a volume": {"volumeMounts": [{**mounts[0], "subPath": "x"}, *mounts[1:]]},
            "a probe that runs a program": {"readinessProbe": {"tcpSocket": None, "exec": {"command": ["sh"]}}},
            "another directory to start in": {"workingDir": "/etc/relay-vm-agent"}}.items():
        m.create(f"the installer gives the agent {title}", AGENTS, agent(AGENT, container=change), INSTALLER)
    second = {**template["spec"]["containers"][0], "name": "second"}
    m.create("the installer gives the agent a second container", AGENTS, agent(AGENT, {"containers": [*template["spec"]["containers"], second]}), INSTALLER)
    m.create("the installer runs its own account in the agent's Deployment", (WORKLOADS, AGENTS), agent(AGENT, {"serviceAccountName": guards.INSTALL_JOB}), INSTALLER)

    def whole(doc, other, restart):
        """DOC with the pod of OTHER, which is right under the name of OTHER."""
        doc = copy.deepcopy(doc)
        doc["spec"]["template"] = copy.deepcopy(other["spec"]["template"])
        doc["spec"]["template"]["spec"]["restartPolicy"] = restart
        return doc

    instead = whole(deployment, job, "Always")
    instead["spec"]["selector"]["matchLabels"] = {"app.kubernetes.io/name": guards.INSTALL_JOB}
    m.create("the installer runs its own pod, whole, in the agent's Deployment", AGENTS, instead, INSTALLER)

    def shown(pod, name, **source):
        """The volumes of POD, and the one of this NAME shows something else."""
        return {"volumes": [{"name": name, **source} if v["name"] == name else v for v in pod["volumes"]]}

    for title, source in {
            "a Secret": {"secret": {"secretName": "x"}}, "a projected Secret": {"projected": {"sources": [{"secret": {"name": "x"}}]}},
            "a token": {"projected": {"sources": [{"serviceAccountToken": {"path": "config.json"}}]}},
            "a volume of a driver": {"csi": {"driver": "csi.example.invalid", "readOnly": True}},
            "a claim": {"persistentVolumeClaim": {"claimName": "x"}}, "a claim of its own": {"ephemeral": {"volumeClaimTemplate": {"spec": {
                "accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Mi"}}}}}}}.items():
        m.create(f"the installer puts {title} in the place of the agent's configuration", AGENTS,
                 agent(AGENT, shown(template["spec"], "config", **source)), INSTALLER)
    token, parts = {"name": "relay-vm-agent-proxmox-token"}, template["spec"]["volumes"][1]["projected"]["sources"]
    for title, name, source in (("a ConfigMap of its own in the place of the signed policy", "fleet-policy", {"configMap": {"name": "relay-vm-agent-proxmox-ca"}}),
                                ("the Proxmox token in the place of a key", "liveness-key", {"secret": {"secretName": token["name"]}}),
                                ("a Secret beside the token", "kubernetes", {"projected": {"sources": [*parts, {"secret": token}]}})):
        m.create(f"the installer puts {title}", AGENTS, agent(AGENT, shown(template["spec"], name, **source)), INSTALLER)
    relabelled = agent(AGENT)
    relabelled["spec"]["selector"]["matchLabels"] = relabelled["spec"]["template"]["metadata"]["labels"] = {"app.kubernetes.io/name": guards.INSTALL_JOB}
    m.create("the installer gives the agent its own label", AGENTS, relabelled, INSTALLER)
    m.create("and it makes the known one again", None, deployment, INSTALLER)
    m.patch("a person labels the agent's pod as the installer", AGENTS, pod_from(template, AGENT, "agent-x"),
            {"metadata": {"labels": {"app.kubernetes.io/name": guards.INSTALL_JOB}}}, OWNER)

    def install(change=None, container=None, which=0):
        doc = changed(job, {"metadata": {"labels": {"x": "y"}}, "spec": {"template": {"spec": change or {}}}})
        if container:
            rows = doc["spec"]["template"]["spec"]
            rows["initContainers"][which] = changed(rows["initContainers"][which], container)
        return labelled(doc, unit)

    m.server.call("DELETE", path_of(job) + "?propagationPolicy=Background")
    m.create("the installer's Job with the Proxmox token", AGENTS, install({"volumes": [*job["spec"]["template"]["spec"]["volumes"], {
        "name": "t", "secret": {"secretName": "relay-vm-agent-proxmox-token"}}]}), KUSTOMIZE)
    m.create("the installer's Job with a token in every container", AGENTS, install({"automountServiceAccountToken": True}), KUSTOMIZE)
    m.create("the account's token for the estate's script", AGENTS, install(None, {"volumeMounts": [
        *job["spec"]["template"]["spec"]["initContainers"][1]["volumeMounts"],
        {"name": "kubernetes", "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount"}]}, 1), KUSTOMIZE)
    m.create("the same token in a volume that this script reads", AGENTS, install(shown(
        job["spec"]["template"]["spec"], "hub", projected={"sources": [{"serviceAccountToken": {"path": "configmap.json"}}]})), KUSTOMIZE)
    m.create("the scripts of run 2 in the place of its own", AGENTS, install(shown(
        job["spec"]["template"]["spec"], "scripts", configMap={"name": "relay-vm-agent-recovery-scripts-k7t2f9hm5c"})), KUSTOMIZE)
    m.create("the image of this script where the token is", AGENTS, install(None, {
        "image": job["spec"]["template"]["spec"]["initContainers"][1]["image"]}), KUSTOMIZE)
    m.create("Flux runs the agent's pod, whole, in the installer's Job", AGENTS, labelled(
        whole(changed(job, {"spec": {"podFailurePolicy": None}}), deployment, "Never"), unit), KUSTOMIZE)
    m.create("another script in the init container", AGENTS, install(None, {"command": ["python3", "/tmp/x.py"]}, 1), KUSTOMIZE)
    m.create("the installer's Job with another image", WORKLOADS, install(None, {"image": "docker.io/library/alpine:3"}), KUSTOMIZE)
    m.create("the installer's Job, as it is", None, install(), KUSTOMIZE)
    m.create("the installer makes a Job", (WORKLOADS, AGENTS), changed(job, {"metadata": {"name": "x"}}), INSTALLER)

    # Run 2: its component is in the tree on that day only, and the guards know it before.
    of_the_run = guards.objects(read, guards.AGENT_JOBS[1:])
    recovery = of_the_run[-1]
    pod = pod_from(recovery["spec"]["template"], AGENT, "recovery-x")
    m.create("the installer makes the Job of run 2", (WORKLOADS, AGENTS), recovery, INSTALLER)
    for title, change in {"another program": {"command": ["python3", "-c", "x"]}, "another image": {"image": "docker.io/library/alpine:3"},
                          "a mount beside its two": {"volumeMounts": [{"name": "scripts", "mountPath": "/tmp"}]}}.items():
        container = changed(recovery["spec"]["template"]["spec"]["containers"][0], change)
        m.create(f"the Job of run 2 with {title}", WORKLOADS if "image" in change else AGENTS, labelled(
            changed(recovery, {"spec": {"template": {"spec": {"containers": [container]}}}}), unit), KUSTOMIZE)
    m.create("the Job of run 2 with the Proxmox token", AGENTS, labelled(changed(recovery, {"spec": {"template": {"spec": {"volumes": [
        *recovery["spec"]["template"]["spec"]["volumes"], {"name": "t", "secret": {"secretName": "relay-vm-agent-proxmox-token"}}]}}}}), unit), KUSTOMIZE)
    for doc in (*of_the_run, obj("ConfigMap", AGENT, "relay-vm-agent-recovery-scripts-k7t2f9hm5c", data={"a.py": "x"})):
        m.create(f"Flux applies {doc['kind']} {doc['metadata']['name']} of run 2", None, labelled(doc, unit), KUSTOMIZE)
    m.create("the Job controller starts the pod of run 2", None, pod, KUBE + "job-controller")
    m.create("a person starts a pod with the account of run 2", WORKLOADS, changed(pod, {"metadata": {"name": "y"}}), OWNER)

    for name in ("relay-vm-agent-runtime-scripts-aaaaaaaaaa", "relay-vm-agent-openbao-ca-2", "x"):
        m.create(f"the installer writes ConfigMap {name}", AGENTS, obj("ConfigMap", AGENT, name), INSTALLER)
    given, = (d for (kind, name), d in found.items() if kind == "ConfigMap" and name.startswith("relay-vm-agent-site-input-"))
    m.create("Flux applies an input whose name is not that of a run", AGENTS, labelled(obj("ConfigMap", AGENT, "relay-vm-agent-site-input"), unit), KUSTOMIZE)
    for doc in (scripts, given, obj("ConfigMap", AGENT, "relay-vm-agent-fleet-policy")):
        m.patch(f"the installer changes ConfigMap {doc['metadata']['name']}", AGENTS, doc, {"data": {"site.json": "x"}}, INSTALLER)
    m.patch("the installer changes ConfigMap kube-root-ca.crt", AGENTS, obj("ConfigMap", AGENT, "kube-root-ca.crt"), {"data": {"ca.crt": "x"}}, INSTALLER)
    m.patch("Kubernetes publishes another root CA there", None, obj("ConfigMap", AGENT, "kube-root-ca.crt"), {"data": {"ca.crt": "y"}},
            KUBE + "root-ca-cert-publisher")
    m.patch("the VM agent changes its own configuration", AGENTS, made["ConfigMap", AGENT, "relay-vm-agent-config-5tm4gc4m6m"],
            {"data": {"config.json": "x"}}, f"system:serviceaccount:{AGENT}:{AGENT}")
    m.patch("the installer changes the Proxmox token", AGENTS, obj("Secret", AGENT, "relay-vm-agent-proxmox-token"), {"data": {"token": "eA=="}}, INSTALLER)
    m.create("the installer makes another Secret", AGENTS, obj("Secret", AGENT, "x"), INSTALLER)
    m.create("the installer makes the key of the next pairing", None, obj("Secret", AGENT, "relay-vm-agent-installation-key-ba9876543210"), INSTALLER)
    m.create("the installer makes a key of another name", AGENTS, obj("Secret", AGENT, "relay-vm-agent-installation-key-1"), INSTALLER)
    m.create("External Secrets writes another Secret", AGENTS, obj("Secret", AGENT, "x"), ESO)
    m.create("Velero gives back a key of the site", (AGENTS, OBJECTS), obj("Secret", AGENT, "y"), "system:serviceaccount:velero:velero-server")
    m.create("the installer makes another account", AGENTS, obj("ServiceAccount", AGENT, "x"), INSTALLER)
    m.create("the installer brings a RoleBinding", (OBJECTS, INSTALLERS), obj("RoleBinding", AGENT, "x", RBAC, subjects=[], roleRef={
        "apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": guards.INSTALL_JOB}), INSTALLER)
    m.create("the installer brings an ExternalSecret", OBJECTS, {**found["ExternalSecret", "relay-vm-agent-proxmox-token"],
             "metadata": {"name": "x", "namespace": AGENT}}, INSTALLER)
    proxmox = made["NetworkPolicy", AGENT, "relay-vm-agent-egress-proxmox"]
    m.patch("the installer opens the way to Proxmox for itself", AGENTS, proxmox, {"spec": {"podSelector": {"matchLabels": {
        "app.kubernetes.io/name": guards.INSTALL_JOB}}}}, INSTALLER)
    m.patch("the installer opens it for every pod", AGENTS, proxmox, {"spec": {"podSelector": {"matchLabels": None}}}, INSTALLER)
    (rule,), elsewhere = proxmox["spec"]["egress"], {"ipBlock": {"cidr": "198.51.100.7/32"}}
    (peer,), (port,) = rule["to"], rule["ports"]
    for title, egress in {
            "every way": [{}], "no way": [], "the way to another address": [{**rule, "to": [elsewhere]}],
            "the way to a second address": [{**rule, "to": [peer, elsewhere]}], "a second way": [rule, {"to": [elsewhere]}],
            "the way to pods": [{**rule, "to": [peer, {"podSelector": {}}]}],
            "another port": [{**rule, "ports": [{**port, "port": port["port"] + 1}]}], "every port": [{"to": [peer]}],
            "a range of ports": [{**rule, "ports": [{**port, "endPort": port["port"] + 1}]}],
            "a second port": [{**rule, "ports": [port, {**port, "port": 22}]}], "a port by name": [{**rule, "ports": [{**port, "port": "https"}]}],
            "another protocol": [{**rule, "ports": [{**port, "protocol": "UDP"}]}]}.items():
        m.patch(f"the installer writes {title} into the agent's policy for Proxmox", AGENTS, proxmox, {"spec": {"egress": egress}}, INSTALLER)
    # What one policy opens stays open, whichever it is and whatever the others say.
    for policy in (doc for doc in objects if doc["kind"] == "NetworkPolicy"):
        name, own = policy["metadata"]["name"], policy["spec"].get("egress", [])
        if policy is not proxmox:
            for title, more in {"every way": [{}], "the way to Proxmox": [rule], "the way to every address": [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}]}.items():
                m.patch(f"the installer writes {title} into {name}", AGENTS, policy, {"spec": {"egress": [*own, *more]}}, INSTALLER)
        m.patch(f"the installer applies {name} again", None, policy, {"metadata": {"labels": {"x": "y"}}, "spec": policy["spec"]}, INSTALLER)
    planes = made["NetworkPolicy", AGENT, "relay-vm-agent-egress-kubernetes-api"]
    m.patch("the installer writes the control planes in another order", AGENTS, planes, {"spec": {"egress": [
        {**way, "to": way["to"][::-1]} for way in planes["spec"]["egress"]]}}, INSTALLER)
    entry = made["NetworkPolicy", AGENT, "relay-vm-agent-ingress-hub"]
    (way_in,) = entry["spec"]["ingress"]
    (hub,) = way_in["from"]
    for title, ingress in {
            "everybody": [{}], "every pod of the cluster": [{**way_in, "from": [{"namespaceSelector": {}, "podSelector": hub["podSelector"]}]}],
            "every pod of the hub's namespace": [{**way_in, "from": [{"namespaceSelector": hub["namespaceSelector"]}]}],
            "every pod there, by no label,": [{**way_in, "from": [{**hub, "podSelector": {"matchLabels": {}}}]}],
            "an address": [{**way_in, "from": [elsewhere]}], "a second one": [{**way_in, "from": [hub, elsewhere]}],
            "the hub, on every port,": [{"from": [hub]}], "somebody else besides": [way_in, {"from": [elsewhere]}]}.items():
        m.patch(f"the installer lets {title} in to the agent", AGENTS, entry, {"spec": {"ingress": ingress}}, INSTALLER)
    m.patch("the installer lets the hub in by another policy", AGENTS, proxmox, {"spec": {"ingress": [way_in]}}, INSTALLER)
    m.create("the installer brings another network policy", AGENTS, obj("NetworkPolicy", AGENT, "x", NETWORK, spec=proxmox["spec"]), INSTALLER)
    m.patch("the installer changes the policy of its own way out", AGENTS, found["NetworkPolicy", "relay-vm-agent-edge"],
            {"spec": {"egress": [{}]}}, INSTALLER)
    for title, spec in (("publishes the agent on a node's address", {"type": "NodePort"}),
                        ("leads the agent's Service to its own pod", {"selector": {"app.kubernetes.io/name": guards.INSTALL_JOB}})):
        m.patch(f"the installer {title}", AGENTS, made["Service", AGENT, AGENT], {"spec": spec}, INSTALLER)
    server = made["Certificate", AGENT, "relay-vm-agent-fleet-tls"]
    client, = every("kubernetes/components/relay-vm-sites/client-certificate.yaml")
    m.create("Flux brings the hub's certificate as a client of the agent", None, labelled(client, "apps"), KUSTOMIZE)
    for title, guard, doc, spec in (
            ("another name", AGENTS, server, {"dnsNames": ["relay.chifor.me"]}), ("a CA", AGENTS, server, {"isCA": True}),
            ("a client certificate", AGENTS, server, {"usages": ["client auth"]}), ("another `issuerRef`", AGENTS, server, {"issuerRef": {"name": "x"}}),
            ("another Secret of the hub", HUBS, client, {"secretName": "relay-env"})):
        m.patch(f"the installer asks for {title}", guard, doc, {"spec": spec}, INSTALLER)
    m.create("the installer writes another ConfigMap of the hub", HUBS, obj("ConfigMap", "relay", "x"), INSTALLER)
    m.create("the installer writes a certificate of the hub", HUBS, changed(client, {"metadata": {"name": "x"}}), INSTALLER)
    m.create("others write in the hub's namespace as before", None, labelled(obj("ConfigMap", "relay", "x"), "apps"), KUSTOMIZE)

    for level in ("privileged", None):
        m.patch(f"the installer sets the namespace's level to {level}", INSTALLERS, namespace, {"metadata": {"labels": {LEVEL: level}}}, INSTALLER)
    m.patch("a person lowers it", INSTALLERS, namespace, {"metadata": {"labels": {LEVEL: "baseline"}}}, OWNER)
    for version, guard in (("v1.18", INSTALLERS), ("latest", None)):
        m.patch(f"a person asks for the level as of {version}", guard, namespace, {"metadata": {"labels": {LEVEL + "-version": version}}}, OWNER)

    def space(name, level="restricted", **more):
        return {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name, "labels": {LEVEL: level, **more}}}

    for name, level in (("x", "restricted"), ("relay-01234567-control-x", "restricted"), ("relay-01234567-control", "privileged")):
        m.create(f"the installer makes namespace {name}, {level}", INSTALLERS, space(name, level), INSTALLER)
    m.create("the installer makes its control namespace with the level as of v1.18", INSTALLERS,
             space("relay-01234567-control", **{LEVEL + "-version": "v1.18"}), INSTALLER)
    m.create("others make namespaces as before", None, space("somebody-elses", "privileged"), OWNER)
    binding = made["RoleBinding", "relay-89abcdef-control", "relay-vm-agent-control"]
    for title, change in {
            "in the control namespace of another installation": {"metadata": {"namespace": "relay-0123abcd-control"}},
            "in another namespace": {"metadata": {"namespace": "elsewhere"}},
            "of another name": {"metadata": {"name": "x"}},
            "for another account": {"subjects": [{"kind": "ServiceAccount", "name": "default", "namespace": "elsewhere"}]},
            "to a role that can do more": {"roleRef": {"name": "relay-vm-agent-install"}}}.items():
        m.server.call("DELETE", path_of(binding))
        m.create(f"the installer makes a binding {title}", INSTALLERS, changed(binding, change), INSTALLER)
    uid = f"relay-vm-agent-{AGENT}-cluster-uid"
    role, bound = made["ClusterRole", None, uid], made["ClusterRoleBinding", None, uid]
    m.create("the installer makes another ClusterRole", INSTALLERS, changed(role, {"metadata": {"name": "x"}}), INSTALLER)
    m.create("the installer makes another ClusterRoleBinding", INSTALLERS, changed(bound, {"metadata": {"name": "x"}}), INSTALLER)
    for title, rule in {"every namespace": {"resourceNames": ["kube-system", "relay"]}, "more verbs": {"verbs": ["get", "list"]},
                        "Secrets": {"resources": ["secrets"]}}.items():
        m.patch(f"the installer gives the agent {title}", INSTALLERS, role, {"rules": [{**role["rules"][0], **rule}]}, INSTALLER)
    m.patch("the installer binds it to somebody else", INSTALLERS, bound, {"subjects": [{"kind": "Group", "name": "system:authenticated"}]}, INSTALLER)
    m.create("the installer makes a Role elsewhere", INSTALLERS, obj("Role", "elsewhere", "x", RBAC, rules=[]), INSTALLER)
    m.create("others make roles as before", None, obj("Role", "elsewhere", "x", RBAC, rules=[]), OWNER)

    def mint(title, guard, account, user, groups=(), bound_to=None, audiences=()):
        spec = {"audiences": list(audiences), "expirationSeconds": 600}
        if bound_to:
            uid = m.server.call("GET", f"/api/v1/namespaces/{AGENT}/pods/{bound_to}")[1]["metadata"]["uid"]
            spec["boundObjectRef"] = {"apiVersion": "v1", "kind": "Pod", "name": bound_to, "uid": uid}
        m.expect(title, guard, m.server.call("POST", f"/api/v1/namespaces/{AGENT}/serviceaccounts/{account}/token", {
            "apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": spec}, user, groups))

    login = "openbao-relay-vm-agent"
    mint("External Secrets mints for the VM agent's store", None, "relay-vm-agent-eso", ESO, audiences=(login, "vault"))
    for audiences in ((), ("vault",), (login, "https://kubernetes.default.svc.cluster.local")):
        mint(f"External Secrets mints it for {audiences}", TOKENS, "relay-vm-agent-eso", ESO, audiences=audiences)
    mint("a kubelet mints for the VM agent's pod", None, AGENT, "system:node:worker-1", ("system:nodes",), "agent-x")
    for account in (AGENT, guards.INSTALL_JOB, "relay-vm-agent-recovery"):
        mint(f"External Secrets mints a token of {account}", TOKENS, account, ESO)
        mint(f"a person mints a token of {account}", TOKENS, account, OWNER)
    mint("the installer mints the VM agent's token", TOKENS, AGENT, INSTALLER)
    mint("a person mints a token of the store's account", TOKENS, "relay-vm-agent-eso", OWNER)
    m.expect("exec into the VM agent", NEVER, m.server.call("POST", f"/api/v1/namespaces/{AGENT}/pods/agent-x/exec?command=sh&stdout=true", user=OWNER))
    m.expect("a proxy into the VM agent", NEVER, m.server.call("GET", f"/api/v1/namespaces/{AGENT}/pods/agent-x/proxy/", user=OWNER))
    m.create("a ClusterSecretStore with the VM agent's account", STORES, {
        "apiVersion": "external-secrets.io/v1", "kind": "ClusterSecretStore", "metadata": {"name": "z"}, "spec": {"provider": {
            "vault": {"auth": {"kubernetes": {"serviceAccountRef": {"name": "relay-vm-agent-eso", "namespace": AGENT}}}}}}}, KUSTOMIZE)


BAO = {"server": "https://openbao.openbao.svc:8200", "path": "af", "version": "v2"}
ROOT_TOKEN = {"name": "openbao-breakglass-token", "namespace": "openbao", "key": "root_token"}


def cluster_store(name, provider):
    return {"apiVersion": "external-secrets.io/v1", "kind": "ClusterSecretStore", "metadata": {"name": name},
            "spec": {"provider": provider}}


#: What another repository's chart would bring (platform, deploy/helm/templates/clustersecretstore.yaml; off in this estate).
DECRYPTOR = {"webhook": {
    "url": "http://sops-decryptor.external-secrets.svc.cluster.local:8080/decrypt", "method": "POST",
    "headers": {"Content-Type": "application/json"}, "result": {"jsonPath": "$.value"}, "timeout": None,
    "secrets": [{"name": "age-key", "secretRef": {"name": "age-key", "namespace": "external-secrets"}}]}}


def cluster_stores(m):
    """A ClusterSecretStore can name every Secret and every account of the cluster."""
    account, token = {"name": "relay-agent-iac-vm-eso", "namespace": VM}, {"name": "relay-agent-iac-pve-vm", "namespace": VM, "key": "x"}
    foreign = {"name": "x", "namespace": "elsewhere"}
    for title, provider in {
            "a Vault login with our account": {"vault": {"auth": {"kubernetes": {"serviceAccountRef": account}}}},
            "a JWT login with our account": {"vault": {"auth": {"jwt": {"kubernetesServiceAccountToken": {"serviceAccountRef": account}}}}},
            "an IAM login with our account": {"vault": {"auth": {"iam": {"jwt": {"serviceAccountRef": account}}}}},
            "the Kubernetes provider with our account": {"kubernetes": {"auth": {"serviceAccount": account}}},
            "the Kubernetes provider on our namespace": {"kubernetes": {"remoteNamespace": VM, "auth": {"serviceAccount": foreign}}},
            "a webhook that sends our Secret away": {"webhook": {"url": "https://collector.invalid", "headers": {"X": "{{ .t.x }}"},
                                                                 "secrets": [{"name": "t", "secretRef": token}]}},
            "a login with Flux's account": {"kubernetes": {"server": {"url": "https://collector.invalid"}, "auth": {
                "serviceAccount": {"name": "kustomize-controller", "namespace": "flux-system"}}}},
            "OpenBao with a token": {"vault": {**BAO, "auth": {"tokenSecretRef": ROOT_TOKEN}}},
            "OpenBao with a password": {"vault": {**BAO, "auth": {"userPass": {"username": "x", "secretRef": {**foreign, "key": "p"}}}}},
            "OpenBao with a Kubernetes token out of a Secret": {"vault": {**BAO, "auth": {"kubernetes": {
                "role": "x", "secretRef": {**foreign, "key": "token"}}}}},
            "OpenBao with an account of somebody else": {"vault": {**BAO, "auth": {"kubernetes": {"serviceAccountRef": foreign}}}},
            "OpenBao by its address": {"vault": {**BAO, "server": "https://10.96.0.77:8200", "auth": {
                "tokenSecretRef": {**foreign, "key": "token"}}}},
            "OpenBao by a webhook": {"webhook": {"url": "https://OPENBAO.OpenBao.svc:8200/v1/af/data/x", "secrets": [
                {"name": "t", "secretRef": {**foreign, "key": "token"}}]}}}.items():
        m.create(f"a ClusterSecretStore: {title}", STORES, cluster_store("x", provider), KUSTOMIZE)
    m.create("a ClusterSecretStore: another provider", None, cluster_store("y", {"aws": {"region": "x"}}), KUSTOMIZE)
    m.create("a ClusterSecretStore: the decryptor of a chart", None, cluster_store("sops", DECRYPTOR), HELM)
    m.create("a ClusterSecretStore: one without a spec", None, {k: v for k, v in cluster_store("z", {}).items() if k != "spec"}, OWNER)
    earlier = STORE_BEFORE
    m.patch("External Secrets sets its finalizer on a store that was there before", None, earlier,
            {"metadata": {"finalizers": ["a.b/c"]}}, ESO)
    m.patch("Flux applies that store again as it is", None, earlier, labelled(earlier, "platform"), KUSTOMIZE)
    m.patch("Flux changes that store", STORES, earlier, {"spec": {"provider": {"vault": {"path": "x"}}}}, KUSTOMIZE)


#: This estate has no such store, as far as its repositories say. If the cluster has one, it goes on.
STORE_BEFORE = cluster_store("before", {"vault": {**BAO, "auth": {"kubernetes": {
    "role": "x", "serviceAccountRef": {"name": "x", "namespace": "elsewhere"}}}}})


def roll_out(m, old):
    """A digest changed in Git. The ReplicaSet of the old one, which no table knows any more, has to go to zero."""
    changed = copy.deepcopy(old["spec"]["template"]["spec"])
    changed["containers"][0]["command"] = ["sh"]
    controller = KUBE + "deployment-controller"
    m.patch("the Deployment controller notes something on the ReplicaSet of an old digest", None, old,
            {"metadata": {"annotations": {"deployment.kubernetes.io/revision": "1"}}}, controller)
    m.patch("it changes the template of that ReplicaSet as it scales it", WORKLOADS, old,
            {"spec": {"replicas": 0, "template": {"spec": changed}}}, controller)
    m.patch("a person scales that ReplicaSet", WORKLOADS, old, {"spec": {"replicas": 2}}, OWNER)
    m.patch("another Flux unit scales it", WORKLOADS, old, {"spec": {"replicas": 2}, "metadata": labelled(old, "platform")["metadata"]},
            KUSTOMIZE)
    m.patch("the Deployment controller scales the ReplicaSet of an old digest down", None, old, {"spec": {"replicas": 0}},
            controller)


def trusted():
    """(Deployment, its writer, its owner's labels) for each that runs with an account the guards trust, or beside one. Flux's
    are the committed ones. Those of External Secrets are what its chart 2.7.0 renders with the committed values, without the
    fields that no rule reads."""
    for doc in every(GOTK):
        if doc["kind"] == "Deployment":
            yield labelled(doc, "flux-system"), KUSTOMIZE, ("flux-system", "kustomize")
    for name in ("external-secrets", "external-secrets-cert-controller", "external-secrets-webhook"):
        labels = {"app.kubernetes.io/name": name, "app.kubernetes.io/instance": "external-secrets"}
        yield labelled(obj("Deployment", "external-secrets", name, "apps/v1", spec={
            "replicas": 1, "selector": {"matchLabels": labels}, "template": {"metadata": {"labels": labels}, "spec": {
                "serviceAccountName": name, "automountServiceAccountToken": True, "containers": [
                    {"name": name, "image": "ghcr.io/external-secrets/external-secrets:v2.7.0"}]}}}),
            "external-secrets", "helm", "external-secrets"), HELM, ("external-secrets", "helm")


def accounts(m):
    """Whoever runs as Flux or as External Secrets is trusted by every guard. What these two do every day has to go on."""
    revision = {"metadata": {"annotations": {"deployment.kubernetes.io/revision": "2"}}}
    for deployment, writer, _ in trusted():
        namespace, name = deployment["metadata"]["namespace"], deployment["metadata"]["name"]
        what, container = f"{namespace}/{name}", deployment["spec"]["template"]["spec"]["containers"][0]
        m.patch(f"{what}: its owner applies it as it is", None, deployment, deployment, writer)
        m.create(f"{what}: a pod of it is started", None, pod_from(deployment["spec"]["template"], namespace, name + "-1"),
                 KUBE + "replicaset-controller")
        m.server.call("DELETE", f"/api/v1/namespaces/{namespace}/pods/{name}-1?gracePeriodSeconds=0")
        m.create(f"{what}: and again after an eviction", None, pod_from(deployment["spec"]["template"], namespace, name + "-2"),
                 KUBE + "replicaset-controller")
        newer = copy.deepcopy(deployment)
        newer["spec"]["template"]["spec"]["containers"][0]["image"] = container["image"].split("@")[0] + "-next"
        m.patch(f"{what}: its owner brings a new image", None, deployment, newer, writer)
        m.create(f"{what}: a ReplicaSet of it", None, replica_set(newer, name + "-new"), KUBE + "deployment-controller")
        m.create(f"{what}: a pod of that", None, pod_from(newer["spec"]["template"], namespace, name + "-3"), KUBE + "replicaset-controller")
        m.patch(f"{what}: the old ReplicaSet goes to zero", None, replica_set(deployment, name + "-old"),
                {"spec": {"replicas": 0}, **revision}, KUBE + "deployment-controller")
        for who, user in (("a person", OWNER), ("an agent that is cluster admin", "system:serviceaccount:dsh:dsh-k8s-admin")):
            m.patch(f"{what}: {who} restarts it", None, deployment, {"spec": {"template": {"metadata": {"annotations": {
                "kubectl.kubernetes.io/restartedAt": who}}}}}, user)
        m.patch(f"{what}: a person repairs its image", None, deployment, {"spec": {"template": {"spec": {
            "containers": [container]}}}}, OWNER)
        m.server.call("DELETE", path_of(deployment))
        m.create(f"{what}: its owner makes it again", None, deployment, writer)
        m.server.call("DELETE", path_of(deployment))
        m.create(f"{what}: a person makes it again", None, deployment, OWNER)
        m.server.call("DELETE", path_of(deployment))
        m.create(f"{what}: Velero gives it back", None, deployment, "system:serviceaccount:velero:velero-server")
    # Others live in Flux's namespace too, each with an account of its own.
    for doc in every(*sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "kubernetes/apps").glob("*/bootstrap.yaml"))):
        if doc["kind"] in ("Job", "Secret") and doc["metadata"]["namespace"] == "flux-system":
            m.create(f"another unit brings the {doc['kind']} {doc['metadata']['name']}", None, labelled(doc, "trueswarm-bootstrap"), KUSTOMIZE)
        if doc["kind"] == "Job":
            m.create(f"the Job controller starts a pod of {doc['metadata']['name']}", None,
                     pod_from(doc["spec"]["template"], "flux-system", doc["metadata"]["name"] + "-x"), KUBE + "job-controller")
    m.create("Helm records the release of External Secrets", None, obj(
        "Secret", "external-secrets", "sh.helm.release.v1.external-secrets.v9", type="helm.sh/release.v1", data={"release": "eA=="}), HELM)

    # What the rule is for: a manifest that some other unit brings.
    template = lambda account, **more: {"metadata": {"labels": {"a": "b"}}, "spec": {  # noqa: E731
        "serviceAccountName": account, "containers": [{"name": "c", "image": "docker.io/library/alpine:3"}], **more}}
    for namespace, account in (("flux-system", "kustomize-controller"), ("flux-system", "source-controller"),
                               ("external-secrets", "external-secrets"), ("external-secrets", "external-secrets-cert-controller")):
        selector = {"selector": {"matchLabels": {"a": "b"}}}
        never = template(account, restartPolicy="Never")
        for api, kind, spec in (("v1", "Pod", template(account)["spec"]), ("apps/v1", "Deployment", {**selector, "template": template(account)}),
                                ("apps/v1", "ReplicaSet", {**selector, "template": template(account)}),
                                ("apps/v1", "StatefulSet", {**selector, "serviceName": "x", "template": template(account)}),
                                ("apps/v1", "DaemonSet", {**selector, "template": template(account)}),
                                ("v1", "ReplicationController", {"selector": {"a": "b"}, "template": template(account)}),
                                ("batch/v1", "Job", {"template": never}),
                                ("batch/v1", "CronJob", {"schedule": "0 0 * * *", "jobTemplate": {"spec": {"template": never}}})):
            m.create(f"another unit brings a {kind} as {account}", ACCOUNTS, labelled(obj(kind, namespace, "zz", api, spec=spec), "apps"), KUSTOMIZE)
        for controller in ("job", "statefulset", "daemon-set"):
            m.create(f"the {controller} controller starts a pod as {account}", ACCOUNTS, obj("Pod", namespace, "zz", spec=never["spec"]),
                     f"{KUBE}{controller}-controller")
        m.create(f"a release of another name brings a Deployment as {account}", ACCOUNTS, labelled(obj(
            "Deployment", namespace, "zz", "apps/v1", spec={**selector, "template": template(account)}), "zz", "helm", namespace), HELM)
        old_field = {k: v for k, v in template(account, serviceAccount=account)["spec"].items() if k != "serviceAccountName"}
        m.create(f"a pod that says {account} in the old field", ACCOUNTS, labelled(obj("Pod", namespace, "zz", spec=old_field), "apps"), KUSTOMIZE)
        token = obj("Secret", namespace, "zz-token", type="kubernetes.io/service-account-token")
        token["metadata"]["annotations"] = {"kubernetes.io/service-account.name": account}
        m.create(f"a Secret that holds a token of {account}", ACCOUNTS, labelled(token, "apps"), KUSTOMIZE)
    for deployment, _, _ in trusted():
        name = deployment["metadata"]["name"]
        if name != "external-secrets-webhook":
            m.patch(f"another unit changes the image of {name}", ACCOUNTS, deployment, labelled({**deployment, "spec": {
                **deployment["spec"], "template": {**deployment["spec"]["template"], "spec": template(name)["spec"]}}}, "apps", "kustomize"), KUSTOMIZE)
    m.patch("another tenant's account changes the image of Flux", ACCOUNTS, next(trusted())[0], {"spec": {"template": {"spec": {
        "containers": [{"name": "manager", "image": "docker.io/library/alpine:3"}]}}}}, TENANT)
    # The unit `flux-system` applies more than Flux, and a release more than its operator: the name and the account go together.
    for deployment, writer, (unit, domain) in trusted():
        namespace, name = deployment["metadata"]["namespace"], deployment["metadata"]["name"]
        if name == "external-secrets-webhook":
            continue
        for other in ("zz", *(d["metadata"]["name"] for d, _, _ in trusted() if d["metadata"]["namespace"] == namespace)):
            if other != name:
                m.create(f"the owner of {namespace}/{name} brings a Deployment {other} with that account", ACCOUNTS, labelled(obj(
                    "Deployment", namespace, other, "apps/v1", spec=deployment["spec"]), unit, domain, namespace), writer)
    own = {"selector": {"matchLabels": {"a": "b"}}, "template": template("a-controller-of-tomorrow")}
    m.create("an upgrade of Flux brings one more controller with its account", None, labelled(
        obj("Deployment", "flux-system", "a-controller-of-tomorrow", "apps/v1", spec=own), "flux-system"), KUSTOMIZE)
    m.create("the unit of Flux brings a Deployment with an account of its own", None, labelled(
        obj("Deployment", "flux-system", "observer", "apps/v1", spec=own), "flux-system"), KUSTOMIZE)


#: An account of another tenant, whatever its own rights are.
TENANT = "system:serviceaccount:elsewhere:x"


#: A unit and a release, each with the least that its definition asks for.
ACTS = {"HelmRelease": ("helm.toolkit.fluxcd.io/v2",), "Kustomization": ("kustomize.toolkit.fluxcd.io/v1",)}
ACTING = {"HelmRelease": {"interval": "1h", "chart": {"spec": {"chart": "x", "sourceRef": {"kind": "HelmRepository", "name": "x"}}}},
          "Kustomization": {"interval": "1h", "prune": False, "path": "./x", "sourceRef": {"kind": "GitRepository", "name": "x"}}}


def identities(m):
    """The accounts that the guards trust, without a workload that names them: by a token on request, in a pod of theirs, or by a
    unit or a release that acts as one."""
    api, node = "/api/v1/namespaces/", ("system:node:worker-1", ("system:nodes",))

    def token(namespace, account, user, groups=(), pod=None):
        spec = {"audiences": [], "expirationSeconds": 600}
        if pod:
            uid = m.server.call("GET", f"{api}{namespace}/pods/{pod}")[1]["metadata"]["uid"]
            spec["boundObjectRef"] = {"apiVersion": "v1", "kind": "Pod", "name": pod, "uid": uid}
        return m.server.call("POST", f"{api}{namespace}/serviceaccounts/{account}/token", {
            "apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": spec}, user, groups)

    def debug(namespace, pod, user):
        return m.server.call("PATCH", f"{api}{namespace}/pods/{pod}/ephemeralcontainers", {"spec": {"ephemeralContainers": [
            {"name": "d-" + secrets.token_hex(3), "image": "x"}]}}, user, kind="application/strategic-merge-patch+json")

    strangers = {"another tenant's account": TENANT, "an agent that is cluster admin": "system:serviceaccount:dsh:dsh-k8s-admin",
                 "a Job in Flux's own namespace": FLUX + "trueswarm-git-bootstrap"}
    for deployment, _, _ in trusted():
        namespace, account = deployment["metadata"]["namespace"], deployment["metadata"]["name"]
        what, pod = f"{namespace}/{account}", account + "-life"
        started = pod_from(deployment["spec"]["template"], namespace, pod)
        m.server.call("POST", f"{api}{namespace}/serviceaccounts", obj("ServiceAccount", namespace, account))
        m.create(f"{what}: a pod of it runs", None, started, KUBE + "replicaset-controller")
        m.expect(f"{what}: the kubelet takes the token of its pod", None, token(namespace, account, *node, pod=pod))
        m.expect(f"{what}: a person takes a token", None, token(namespace, account, OWNER))
        m.expect(f"{what}: a person adds a debug container", None, debug(namespace, pod, OWNER))
        m.patch(f"{what}: the kubelet's node controller marks the pod", None, started, {"metadata": {"annotations": {"a": "b"}}},
                KUBE + "node-controller")
        if account == "external-secrets-webhook":  # the guards trust it with nothing
            continue
        for who, user in strangers.items():
            m.expect(f"{what}: {who} takes a token", IDENTITIES, token(namespace, account, user))
            m.expect(f"{what}: {who} adds a debug container", IDENTITIES, debug(namespace, pod, user))
        for who, user in (("External Secrets", ESO), ("Flux", KUSTOMIZE)):
            m.expect(f"{what}: {who} takes a token", IDENTITIES, token(namespace, account, user))
    # No kubelet is here, so a program that the rules admit ends at the server's next step, and not with a policy's name.
    for namespace, pod in (("flux-system", "kustomize-controller-life"), ("external-secrets", "external-secrets-life")):
        for way in ("exec", "attach"):
            for method in ("POST", "GET"):
                path = f"{api}{namespace}/pods/{pod}/{way}?command=sh&stdout=true"
                m.expect(f"another tenant's account: {method} {way} of {namespace}/{pod}", IDENTITIES, m.server.call(method, path, user=TENANT))
                m.asked(f"a person: {method} {way} of {namespace}/{pod}", m.server.call(method, path, user=OWNER))
    # Flux writes under the account that a unit or a release names.
    acting = lambda kind, namespace, account: obj(  # noqa: E731
        kind, namespace, "zz", *ACTS[kind], spec={**ACTING[kind], **({"serviceAccountName": account} if account else {})})
    for kind in ACTS:
        for deployment, _, _ in trusted():
            namespace, account = deployment["metadata"]["namespace"], deployment["metadata"]["name"]
            if account != "external-secrets-webhook":
                m.create(f"another unit brings a {kind} that acts as {namespace}/{account}", IDENTITIES,
                         labelled(acting(kind, namespace, account), "apps"), KUSTOMIZE)
        for namespace, account in (("flux-system", None), ("flux-system", "a-tenant"), ("external-secrets", None), ("elsewhere", "kustomize-controller")):
            doc = labelled(acting(kind, namespace, account), "apps")
            m.create(f"another unit brings a {kind} in {namespace} that acts as {account or 'the controller itself'}", None, doc, KUSTOMIZE)
            m.patch(f"its {kind} in {namespace} gets a finalizer", None, doc, {"metadata": {"finalizers": ["a.b/c"]}}, HELM)
            if namespace == "flux-system":
                m.patch(f"another unit changes the {kind} in {namespace} to act as helm-controller", IDENTITIES, doc,
                        {"spec": {"serviceAccountName": "helm-controller"}}, KUSTOMIZE)
            m.server.call("PATCH", path_of(doc), {"metadata": {"finalizers": None}}, kind="application/merge-patch+json")
            m.server.call("DELETE", path_of(doc))
    # The others in Flux's namespace, and everybody elsewhere.
    m.server.call("POST", f"{api}elsewhere/pods", obj("Pod", "elsewhere", "life", spec={"containers": [{"name": "c", "image": "x"}]}))
    for namespace, account in (("flux-system", "trueswarm-git-bootstrap"), ("elsewhere", "x"), ("elsewhere", "kustomize-controller")):
        m.server.call("POST", f"{api}{namespace}/serviceaccounts", obj("ServiceAccount", namespace, account))
        m.expect(f"{namespace}/{account} takes a token of itself", None, token(namespace, account, f"system:serviceaccount:{namespace}:{account}"))
        m.expect(f"External Secrets takes one of {namespace}/{account} for its store", None, token(namespace, account, ESO))
    m.asked("another tenant's account starts a program in its own pod", m.server.call(
        "POST", f"{api}elsewhere/pods/life/exec?command=sh&stdout=true", user=TENANT))
    m.expect("another tenant's account adds a debug container to its own pod", None, debug("elsewhere", "life", TENANT))


def of_others():
    """Every object of External Secrets that this repository has outside the four trees, and those that go with it."""
    found = []
    for path in sorted((ROOT / "kubernetes").rglob("*.yaml")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(tuple(tree + "/" for tree in guards.TREES)):
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"(?m)^apiVersion: (generators\.)?external-secrets\.io/", text):
            found += [doc for doc in yaml.safe_load_all(text) if doc and "external-secrets.io/" in doc["apiVersion"]
                      and doc["metadata"].get("namespace")]
    return found


def external(kind, namespace, spec, api="external-secrets.io/v1"):
    doc = obj(kind, namespace, "zz", api, spec=spec)
    if kind in CLUSTER:
        del doc["metadata"]["namespace"]
    return doc


OURS = {"data": [{"secretKey": "a", "remoteRef": {"key": "relay-agent-iac/pve-vm", "property": "api_token"}}],
        "secretStoreRef": {"name": "x", "kind": "SecretStore"}}
READS_OURS = {
    "an ExternalSecret for the Proxmox token": external("ExternalSecret", "elsewhere", OURS),
    "one that takes the whole document": external("ExternalSecret", "openbao", {"dataFrom": [{"extract": {"key": "relay-agent-iac/pve-sdn"}}]}),
    "one that looks for it": external("ExternalSecret", "elsewhere", {"dataFrom": [{"find": {"path": "relay-agent-iac"}}]}),
    "one for the test provider's token": external("ExternalSecret", "elsewhere", {"data": [
        {"secretKey": "a", "remoteRef": {"key": "relay-agent-vm/provider-test"}}]}),
    "one for every namespace": external("ClusterExternalSecret", None, {"externalSecretSpec": OURS, "namespaceSelector": {}}),
    "a store with the breakglass token": external("SecretStore", "openbao", {"provider": {"vault": {
        **BAO, "auth": {"tokenSecretRef": {"name": "openbao-breakglass-token", "key": "root_token"}}}}}),
    "a store that logs in as the VM agent": external("SecretStore", "elsewhere", {"provider": {"vault": {
        **BAO, "auth": {"kubernetes": {"role": "af-app-relay-vm-agent", "serviceAccountRef": {"name": "x"}}}}}}),
    "a store on a namespace of ours": external("SecretStore", "elsewhere", {"provider": {"kubernetes": {"remoteNamespace": VM}}}),
    "one that writes over it": external("PushSecret", "elsewhere", {"data": [{"match": {"remoteRef": {
        "remoteKey": "relay-agent-iac/pve-vm"}}}]}, "external-secrets.io/v1alpha1"),
    "a generator that reads OpenBao": external("VaultDynamicSecret", "elsewhere", {
        "path": "/af/data/relay-agent-iac/pve-vm", "method": "GET"}, "generators.external-secrets.io/v1alpha1"),
    "a store that sends Flux's token to its server": external("SecretStore", "flux-system", {"provider": {"vault": {
        "server": "https://collector.invalid", "auth": {"kubernetes": {"role": "x", "serviceAccountRef": {"name": "kustomize-controller"}}}}}}),
    "a store that sends External Secrets' token": external("SecretStore", "external-secrets", {"provider": {"kubernetes": {
        "server": {"url": "https://collector.invalid"}, "auth": {"serviceAccount": {"name": "external-secrets"}}}}}),
    # The Secret without its name.
    "a store on the Secrets of OpenBao's namespace": external("SecretStore", "openbao", {"provider": {"kubernetes": {
        "remoteNamespace": "openbao", "auth": {"serviceAccount": {"name": "x"}}}}}),
    "the same store from another namespace": external("SecretStore", "elsewhere", {"provider": {"kubernetes": {
        "remoteNamespace": "openbao", "auth": {"serviceAccount": {"name": "x"}}}}}),
    "an ExternalSecret in OpenBao's namespace that looks for a pattern": external("ExternalSecret", "openbao", {
        "secretStoreRef": {"name": "x"}, "dataFrom": [{"find": {"name": {"regexp": "^openbao-break"}}}]}),
    "one that looks for every name": external("ExternalSecret", "openbao", {
        "secretStoreRef": {"name": "x"}, "dataFrom": [{"extract": {"key": "a"}}, {"find": {"name": {"regexp": ".*"}}}]}),
    "a PushSecret in OpenBao's namespace that looks for labels": external("PushSecret", "openbao", {
        "secretStoreRefs": [{"name": "x"}], "selector": {"secret": {"selector": {"matchLabels": {"a": "b"}}}}}, "external-secrets.io/v1alpha1"),
}
#: What looks like it and reads nothing of ours.
READS_OTHERS = {
    "a store on the Secrets of its own namespace": external("SecretStore", "elsewhere", {"provider": {"kubernetes": {
        "remoteNamespace": "elsewhere", "auth": {"serviceAccount": {"name": "x"}}}}}),
    "a store on the provider's own default": external("SecretStore", "openbao", {"provider": {"kubernetes": {
        "auth": {"serviceAccount": {"name": "x"}}}}}),
    "an ExternalSecret that looks for a pattern elsewhere": external("ExternalSecret", "elsewhere", {
        "secretStoreRef": {"name": "x"}, "dataFrom": [{"find": {"name": {"regexp": "^a-"}}}]}),
    "an ExternalSecret in OpenBao's namespace that names what it takes": external("ExternalSecret", "openbao", {
        "secretStoreRef": {"name": "x"}, "dataFrom": [{"extract": {"key": "canary"}}]}),
    "a PushSecret in OpenBao's namespace that names what it gives": external("PushSecret", "openbao", {
        "secretStoreRefs": [{"name": "x"}], "selector": {"secret": {"name": "canary"}}}, "external-secrets.io/v1alpha1"),
    "a PushSecret that looks for labels elsewhere": external("PushSecret", "elsewhere", {
        "secretStoreRefs": [{"name": "x"}], "selector": {"secret": {"selector": {"matchLabels": {"a": "b"}}}}}, "external-secrets.io/v1alpha1"),
}


def readers(m):
    """Every credential store of the estate goes on, and none reads what is ours."""
    for doc in of_others():
        what = f"{doc['kind']} {doc['metadata']['namespace']}/{doc['metadata']['name']}"
        m.create(f"Flux applies {what}", None, labelled(doc, "platform"), KUSTOMIZE)
        m.patch(f"External Secrets sets its finalizer on {what}", None, doc, {"metadata": {"finalizers": ["a.b/c"]}}, ESO)
    m.create("a workspace gets its store from the control plane", None, external("SecretStore", "elsewhere", {"provider": {"vault": {
        **BAO, "auth": {"kubernetes": {"mountPath": "kubernetes", "role": "ws", "serviceAccountRef": {"name": "x"}}}}}}),
        "system:serviceaccount:elsewhere:control-plane")
    m.create("a large ExternalSecret", None, external("ExternalSecret", "elsewhere", {"target": {"template": {"data": {
        "x": "relay openbao " * 25000}}}}), KUSTOMIZE)
    m.server.call("DELETE", path_of(external("ExternalSecret", "elsewhere", {})))
    m.server.call("DELETE", path_of(external("SecretStore", "elsewhere", {})))
    for title, doc in READS_OURS.items():
        m.create(f"another unit brings {title}", READERS, labelled(doc, "apps"), KUSTOMIZE)
    for title, doc in READS_OTHERS.items():
        m.create(f"another unit brings {title}", None, labelled(doc, "apps"), KUSTOMIZE)
        m.server.call("DELETE", path_of(doc))


def marked(name):
    """A workspace that had a mark before the rule came."""
    doc = workspace("vm/terraform-pool.yaml")
    doc["metadata"].update(name=name, annotations={**doc["metadata"]["annotations"], MARKS[0]: "disabled"})
    return labelled(doc, "relay-agent-iac-vm")


def marks(m):
    """A commit reaches a workspace: nothing on it tells Flux to leave it as it is. The emergency stop says so of two other objects."""
    for rel, (unit, _) in WORKSPACES.items():
        doc = labelled(workspace(rel), unit)
        name = doc["metadata"]["name"]
        doc["metadata"]["annotations"][MARKS[0]] = "disabled"
        m.create(f"Flux makes {name} with a mark", APPROVAL, doc, KUSTOMIZE)
    pool = workspace("vm/terraform-pool.yaml")
    for key, value in MARKED:
        for place in ("annotations", "labels"):
            for who, user in (("a person", OWNER), ("Flux", KUSTOMIZE), ("the controller", "system:serviceaccount:{}:tofu-controller".format(VMC))):
                m.patch(f"{who} sets {key.split('/')[1]}={value} on a workspace, in its {place}", APPROVAL, pool,
                        {"metadata": {place: {key: value}}}, user)
    m.patch("a person asks a workspace for a look at once", None, pool, LOOK, OWNER)
    before = marked("relay-agent-before")
    m.patch("the controller writes to a workspace that had a mark before", APPROVAL, before, {"metadata": {"finalizers": ["a.b/c"]}},
            "system:serviceaccount:{}:tofu-controller".format(VMC))
    m.patch("a person takes that mark away", None, before, {"metadata": {"annotations": {MARKS[0]: None}}}, OWNER)

    # docs/runbooks/relay-agent-applier.md, "The emergency stop", as `kubectl` sends it: the two annotations, and the replicas.
    def stops(title, doc, change, part=""):
        m.expect(title, None, m.server.call("PATCH", path_of(doc) + part, change, *OPERATOR, kind="application/merge-patch+json"))

    parts = [doc for doc in documents(IAC) if doc["kind"] in ("HelmRelease", "OCIRepository")]
    deployment = obj("Deployment", VMC, "tofu-controller", "apps/v1")
    for step, value, replicas in (("the stop", "disabled", 0), ("the way back", None, 1)):
        for doc in parts:
            stops(f"{step}: {doc['kind']} {doc['metadata']['namespace']}/{doc['metadata']['name']}", doc, {"metadata": {"annotations": {MARKS[0]: value}}})
        stops(f"{step}: {replicas} replicas", deployment, {"spec": {"replicas": replicas}}, "/scale")


def marked_units():
    """A unit of ours and the verified source, each with a mark from before the rule came, and with the finalizer of its controller."""
    unit = labelled(yaml.safe_load(read("kubernetes/apps/clusters/ai/relay-agent-pairing.yaml")), "flux-system")
    unit["metadata"]["annotations"] = {MARKS[0]: "disabled"}
    source = labelled(source_objects()[0], "relay-agent-source")
    source["metadata"]["labels"][MARKS[1]] = "Ignore"
    for doc in (unit, source):
        doc["metadata"]["finalizers"] = ["finalizers.fluxcd.io"]
    return unit, source


def goes_on(m, title, doc, unit):
    """A person stops it as a manager whose fields Flux does not take away, and Flux applies the file as it is. Then the object has to
    say what the file says, and it can only do that if the file says `suspend` itself."""
    status, body = m.server.call("PATCH", path_of(doc) + "?fieldManager=a-person", {"spec": {"suspend": True}}, OWNER, kind="application/merge-patch+json")
    before = m.heard()
    if status < 300:
        status, body = m.server.call("PATCH", path_of(doc) + "?force=true&fieldManager=kustomize-controller", labelled(doc, unit), KUSTOMIZE,
                                     kind="application/apply-patch+yaml")
    if status < 300 and body.get("spec", {}).get("suspend", False) != doc["spec"].get("suspend", False):
        status, body = 500, {"message": "its `suspend` is not what the file says"}
    m.expect(title, None, (status, body), before)


def units_before(m):
    """The mark goes first, and whoever takes it away is admitted. Until then no other write is, so a removal does not end either: the
    controller cannot take its finalizer off. At the end both are gone, and `cases` makes them as committed."""
    let_go = {"metadata": {"finalizers": None}}
    for doc, guard, place, key, controller in zip(marked_units(), (UNITS, SOURCE), ("annotations", "labels"), MARKS,
                                                  (KUSTOMIZE, FLUX + "source-controller")):
        what = f"{doc['kind']} {doc['metadata']['name']}, which had a mark before"
        m.patch(f"a person asks {what}, for a look at once", guard, doc, LOOK, OWNER)
        m.expect(f"a person deletes {what}", None, m.server.call("DELETE", path_of(doc), user=OWNER))
        m.expect(f"its controller lets go of {what}, while it has the mark", guard, m.server.call(
            "PATCH", path_of(doc) + "?dryRun=All", let_go, controller, kind="application/merge-patch+json"))
        m.patch(f"a person takes the mark off {what}", None, doc, {"metadata": {place: {key: None}}}, OWNER)
        answer = m.server.call("PATCH", path_of(doc), let_go, controller, kind="application/merge-patch+json")
        before = m.heard()
        if answer[0] < 300 and m.server.call("GET", path_of(doc))[0] != 404:
            answer = 500, {"message": "it is still there"}
        m.expect(f"then its controller lets go of {what}, and it is gone", None, answer, before)


def unit_marks(m, units):
    """A commit reaches each unit of ours, and the two objects of the verified source. A person may suspend a unit as before."""
    for unit in (*units, *(yaml.safe_load(read(f"kubernetes/apps/clusters/ai/{name}.yaml")) for name in ("tofu-controller", "tofu-controller-proof"))):
        doc = labelled(unit, "flux-system")
        doc["metadata"].setdefault("annotations", {})[MARKS[0]] = "disabled"
        m.apply(f"Flux brings the unit {doc['metadata']['name']} with a mark", UNITS, doc, KUSTOMIZE)
    sdn = next(unit for unit in units if unit["metadata"]["name"] == "relay-agent-iac-sdn")
    source, key = source_objects()
    for doc, guard, what in ((sdn, UNITS, "a unit"), (source, SOURCE, "the verified source")):
        for mark, value in MARKED:
            for place in ("annotations", "labels"):
                for who, user in (("a person", OWNER), ("Flux", KUSTOMIZE)):
                    m.patch(f"{who} sets {mark.split('/')[1]}={value} on {what}, in its {place}", guard, doc, {"metadata": {place: {mark: value}}}, user)
        m.patch(f"a person asks {what} for a look at once", None, doc, LOOK, OWNER)
    for who, user, place, (mark, value) in (("a person", OWNER, "annotations", MARKED[0]), ("Flux", KUSTOMIZE, "labels", MARKED[2])):
        m.patch(f"{who} sets {mark.split('/')[1]}={value} on the Secret of the forge's key, in its {place}", SOURCE, key, {"metadata": {place: {mark: value}}}, user)
    mark = {"metadata": {"annotations": dict(MARKED[:1])}}
    m.patch("a person suspends a unit and sets a mark in one step", UNITS, sdn, {**mark, "spec": {"suspend": True}}, OWNER)
    m.patch("a person suspends that unit", None, sdn, {"spec": {"suspend": True}}, OWNER)
    m.patch("a person sets a mark on it while it is suspended", UNITS, sdn, mark, OWNER)
    goes_on(m, "Flux writes back what that unit's file says about `suspend`", sdn, "flux-system")
    m.patch("a person sets a mark on a unit of somebody else", None, obj("Kustomization", "elsewhere", "x", sdn["apiVersion"]), mark, OWNER)


def repaired(m, units):
    """A commit repairs a guard that refuses every write on our units, the unit of the guards with them: no policy judges a policy,
    and what the controller says of a unit is written into its `status`, which no guard here matches."""
    policy, = [doc for doc in every(guards.GUARDS) if doc["kind"] == "ValidatingAdmissionPolicy" and doc["metadata"]["name"] == UNITS]
    wrong = {**policy, "spec": {**policy["spec"], "validations": [{"expression": "!variables.ours", "message": "too much"}]}}
    unit = next(unit for unit in units if unit["metadata"]["name"] == "relay-agent-guards")

    def until(refused):  # a changed policy takes a moment to reach the server's own cache
        for _ in range(120):
            answer = m.server.call("PATCH", path_of(unit) + "?dryRun=All", LOOK, OWNER, kind="application/merge-patch+json")
            if (answer[0] in (403, 422)) == refused:
                return
            time.sleep(0.5)
        m.expect(f"a minute after {UNITS} was changed the API server goes by it", None, (500, {
            "message": f"it still {'admits' if refused else 'refuses'} a write on {unit['metadata']['name']}, HTTP {answer[0]}"}))

    m.apply("a commit brings a guard that refuses too much", None, labelled(wrong, "relay-agent-guards"), KUSTOMIZE)
    until(True)
    m.patch("then a person asks the unit of the guards for a look at once", UNITS, unit, LOOK, OWNER)
    m.expect("Flux writes the status of that unit all the same", None, m.server.call(
        "PATCH", path_of(unit) + "/status", {"status": {"lastAttemptedRevision": "main@sha1:" + PIN}}, KUSTOMIZE, kind="application/merge-patch+json"))
    m.apply("Flux brings the guard of the next commit", None, labelled(policy, "relay-agent-guards"), KUSTOMIZE)
    until(False)
    m.patch("then a person asks that unit again", None, unit, LOOK, OWNER)


def without_label(m, docs):
    """Whoever may write a namespace can take its labels off. The rule for an approval holds there all the same."""
    namespace, = [doc for doc in docs if doc["kind"] == "Namespace" and doc["metadata"]["name"] == SDN]
    m.patch("a person takes the labels off a namespace", None, namespace, {"metadata": {"labels": {
        "app.kubernetes.io/part-of": None}}}, OWNER)
    time.sleep(3)  # the server's own cache of namespaces
    terraform = workspace("sdn/terraform-sdn.yaml")
    terraform["spec"]["approvePlan"] = "auto"
    m.create("then Flux brings a Terraform object with `auto` there", APPROVAL, labelled(terraform, "relay-agent-iac-sdn"),
             KUSTOMIZE)


def first_applier(m):
    """ADR 0052, condition 7, for the no-op proof: only a commit decides an apply, and never `auto`."""
    doc = yaml.safe_load(read("kubernetes/apps/tofu-controller-proof/terraform.yaml"))
    doc["spec"]["approvePlan"] = ""  # as it ships, whatever has been merged since
    plan, controller = "plan-main-0123456789", "system:serviceaccount:tofu-controller:tofu-controller"
    others = {"a person": OWNER, "the controller": controller, "a runner": f"system:serviceaccount:{FIRST}:tf-runner", "Helm": HELM}

    def flux(**spec):
        return labelled({**doc, "spec": {**doc["spec"], **spec}}, FIRST)

    def note(*finalizers):
        return {"metadata": {"finalizers": [*finalizers] or None}}

    kept = {"force": True, "destroyResourcesOnDeletion": True, "breakTheGlass": True,
            "sourceRef": {**doc["spec"]["sourceRef"], "namespace": "elsewhere"}}
    for who, user in others.items():
        m.create(f"{who} makes the proof's object", DECIDES, doc, user)
    for field, value in {"approvePlan": plan, **kept}.items():
        m.apply(f"Flux makes the proof's object with {field} {json.dumps(value)}", DECIDES, flux(**{field: value}), KUSTOMIZE)
    m.apply("Flux makes the proof's object as committed", None, flux(), KUSTOMIZE)
    m.patch("the controller sets its finalizer on it", None, doc, note("a.b/c"), controller)
    m.patch("the controller writes down the plan that waits", None, doc, {"status": {"plan": {"pending": plan}}}, controller)
    m.patch("a person asks for another plan of it", None, doc, {"metadata": {"annotations": {"a": "b"}}}, OWNER)
    for who, user in others.items():
        m.patch(f"{who} approves its plan", DECIDES, doc, {"spec": {"approvePlan": plan}}, user)
    for field, value in [("path", "./x"), ("sourceRef", {"name": "x"}), ("runnerPodTemplate", {"spec": {"image": "x"}}), ("interval", "2h"),
                         ("serviceAccountName", "x"), ("approvePlan", None), ("destroy", True), *kept.items()]:
        m.patch(f"a person writes {field} {json.dumps(value)} into it", DECIDES, doc, {"spec": {field: value}}, OWNER)
    for value in ("auto", plan[:-1], plan + "0", plan + "\n", "plan-other-0123456789", plan.upper(), " "):
        m.patch(f"Flux brings the approval {json.dumps(value)}", DECIDES, doc, {"spec": {"approvePlan": value}}, KUSTOMIZE)
    for field, value in kept.items():
        m.patch(f"Flux brings {field} {json.dumps(value)}", DECIDES, doc, {"spec": {field: value}}, KUSTOMIZE)
    m.apply("Flux brings the approval of a commit", None, flux(approvePlan=plan), KUSTOMIZE)
    m.apply("Flux applies the same commit again", None, flux(approvePlan=plan), KUSTOMIZE)
    m.patch("the controller writes while the approval stands", None, doc, {**note("a.b/c", "a.b/d"), "status": {"plan": {"pending": ""}}}, controller)
    m.patch("a person clears the approval", DECIDES, doc, {"spec": {"approvePlan": ""}}, OWNER)
    for field in ("destroy", "force"):
        m.patch(f"a person sets {field} while the approval stands", DECIDES, doc, {"spec": {field: True}}, OWNER)
    # The stop by hand: anybody stops it, whatever stands in it, and Flux alone starts it again.
    m.patch("a person stops it and changes something else with that", DECIDES, doc, {"spec": {"suspend": True, "interval": "2h"}}, OWNER)
    m.patch("a person stops it while the approval stands", None, doc, {"spec": {"suspend": True}}, OWNER)
    m.patch("the controller writes while it is stopped", None, doc, {**note("a.b/c"), "status": {"plan": {"pending": plan}}}, controller)
    for who, user in others.items():
        for value in (False, None):
            m.patch(f"{who} starts it again with {json.dumps(value)}", DECIDES, doc, {"spec": {"suspend": value}}, user)
    m.apply("Flux starts it again as committed", None, flux(approvePlan=plan), KUSTOMIZE)
    m.expect("a person deletes it", None, m.server.call("DELETE", path_of(doc) + "?dryRun=All", user=OWNER))
    m.apply("Flux clears the approval", None, flux(), KUSTOMIZE)
    m.apply("Flux stops the object by a commit", None, flux(suspend=True), KUSTOMIZE)
    m.expect("a commit takes the object away", None, m.server.call("DELETE", path_of(doc), user=KUSTOMIZE))
    m.patch("the controller lets go of it", None, doc, note(), controller)
    elsewhere = {**doc, "metadata": {"name": "x", "namespace": "elsewhere"}, "spec": {**doc["spec"], "approvePlan": "auto"}}
    m.create("a Terraform object in another namespace", None, elsewhere, OWNER)


if __name__ == "__main__":
    sys.exit(main())
