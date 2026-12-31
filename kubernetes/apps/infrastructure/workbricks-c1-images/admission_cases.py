#!/usr/bin/env python3
"""Run the Workbricks cell's image admission cases (cases.json) against one namespace (ADR 0051).

Every request is a server-side DRY RUN (dryRun=All): nothing is ever stored. Two runners use this file:
  * the negative-test Jobs (negative-tests.yaml): in-cluster, as ServiceAccount
    workbricks-release/workbricks-c1-images-test, which may only impersonate
    flux-system/workbricks-c1-reconciler; `as: admin` and `as: cnpg-operator` cases are skipped there;
  * scripts/tests/test-workbricks-c1-images-kind.sh: through `kubectl proxy` on a kind cluster, with
    --admin (requests without impersonation are cluster-admin) and --check-reasons.
A case runs `as` the reconciler, the admin (kind only) or CloudNativePG's operator (`cnpgOperator`, impersonated: kind
only, the Jobs can impersonate the reconciler alone). Its outcome is `expect`, except in a namespace on its `admitIn`
list, where it is `admit` (the operator's bootstrap-controller and the allowlist's entries are admitted in
workbricks-c1-data only); its reason is
`reason`, except in a namespace its `reasonIn` maps to another (there the exempt init container leaves a sibling's
rule as the refusal).

Outcomes: `admit` (2xx); `kyverno` (refused by one of the case list's `policies`: "Policy <name> failed: <text>",
reason the token whose WHOLE validation message (cases.json `messages`, pinned to the policy by
scripts/tests/test_workbricks_c1_images.py) <text> is, else none; or "Policy <name> error: ..." naming the registry's
MANIFEST lookup of one of THIS case's references that the runner lists as `unserved`, answered MANIFEST_UNKNOWN
or NAME_UNKNOWN, reason `missing-image`); `policy-error` (any other "Policy <name> error:", such as an
unreachable registry, a 404 from anything but that manifest lookup, or a CEL evaluation error); `rbac` (403 Forbidden by RBAC, naming the
impersonated user, before admission; reason `forbidden` when it is the API server's exact text for this request's
verb, resource and namespace); `other` (anything else, including a failed lookup of an update target).
An inconclusive answer is a FAILURE, never a pass. A case passes only when its outcome is its `expect`; with
--check-reasons (the Jobs and the kind host runs) its reason must also be the case's one `reason`, any other fails
it, with one exception: a refusal for the missing image of a reference the runner declares `unserved`, of a case
whose reason is a policy rule, proves the refusal but not the rule (Kyverno fetches before the rules run), so the
case is `skip` ("unprovable", listed in RESULT `reasons_unproven`), never `pass`; and a declared-unserved
reference refused by a rule FAILS (the declaration is stale). One
`CASE {json}` line per case, then `RESULT {json}`; RESULT's `inputs` holds the sha256 of each unit file
(INPUT_FILES) found next to --cases, which is what the Job mounted. Exit 0 when no case failed, 1 when one did,
2 on a usage or input error. kind_gate() is the kind harness's verdict over all six runs, fail_closed() its
registry-down verdict, live_gate() the operator's live gate (live_gate.py). Stdlib only.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
HELPER_ROLES = ("signed", "signed-standby")
KIND_PATHS = {
    "Pod": ("/api/v1", "pods"),
    "Deployment": ("/apis/apps/v1", "deployments"),
    "StatefulSet": ("/apis/apps/v1", "statefulsets"),
    "DaemonSet": ("/apis/apps/v1", "daemonsets"),
    "Job": ("/apis/batch/v1", "jobs"),
    "CronJob": ("/apis/batch/v1", "cronjobs"),
}
OPS = ("create", "set-image", "ephemeral")
EXPECTS = ("kyverno", "rbac", "admit")
# The policy rules a refusal names (cases.json `messages`: token -> the rule's whole validation message).
RULE_REASONS = ("annotation", "digest", "signature")
REASONS = RULE_REASONS + ("missing-image",)
# The cases the REGISTRY_* step requires to PASS live (live_gate.py --require-pass): the unsigned subjects, whose
# signature rule only a served unsigned workbricks/sandbox digest can reach (docs/runbooks/workbricks-cell.md).
REGISTRY_PASS = ("unsigned-digest", "statefulset-unsigned", "daemonset-unsigned")
# The registry's answer for a reference it does not serve: zot's 404 body carries MANIFEST_UNKNOWN (a digest or
# tag it never received) or NAME_UNKNOWN (a repository it does not hold), as go-containerregistry reports it.
MISSING_CODES = r"(?:MANIFEST_UNKNOWN|NAME_UNKNOWN)"
# The unit files the Jobs mount (kustomization.yaml's configMapGenerator, keyed by file name); RESULT carries
# their sha256.
INPUT_FILES = ("admission_cases.py", "cases.json", "image-policy.yaml", "live-images.json")
LIVE_JOBS = tuple(f"workbricks-c1-images-test-{j}" for j in ("c1", "data", "sandbox"))
# The Flux Kustomizations the live gate needs at the intended revision: the policies' unit, and the unit that
# ships the Jobs (workbricks-release's guards admit a Flux-written Job there only from that unit).
LIVE_UNITS = ("workbricks-c1-images", "workbricks-release")
# CloudNativePG's operator Deployment (the platform repository's HelmRelease cnpg-operator, chart cloudnative-pg): the
# live gate reads its OPERATOR_IMAGE_NAME and ServiceAccount, the two trust roots of the policies' bootstrap-controller
# exception (ADR 0051, decision 3 as amended, R4).
CNPG_OPERATOR = ("cnpg-system", "cnpg-operator-cloudnative-pg")
# The namespace whose ReplicaSets the bootstrap-controller exception trusts (the replicaset-controller's pods): the live
# gate reads its ReplicaSets (replicaset_gate).
CNPG_DATA = "workbricks-c1-data"
# The ReplicaSet guard (policy/replicaset-guard.yaml): its ValidatingAdmissionPolicy and binding share this name. The
# live gate trusts a ReplicaSet in CNPG_DATA carrying bootstrap-controller only if it was created at least this long
# after the guard's later creationTimestamp (guard_since).
GUARD = "workbricks-c1-data-replicasets"
GUARD_SETTLE_SECONDS = 60
# How the policies' cnpgWrite names the operator: the requester of its own writes.
CNPG_REQUESTER = re.compile(r"request\.userInfo\.username == '([^']+)' &&\s*request\.kind\.kind in "
                            r"\['Pod', 'Job', 'Deployment'\]")
ADMIN_ONLY = "as=admin runs on the kind cluster only"
CNPG_ONLY = "as=cnpg-operator runs on the kind cluster only"
# The identities only the kind host runner (--admin) has: why the in-cluster Jobs skip their cases.
KIND_ONLY = {"admin": ADMIN_ONLY, "cnpg-operator": CNPG_ONLY}
AS = ("reconciler",) + tuple(KIND_ONLY)


class InputError(Exception):
    pass


def load_cases(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    cases = doc.get("cases")
    if not isinstance(cases, list) or not cases:
        raise InputError("cases.json: no cases")
    if not isinstance(doc.get("reconciler"), str) or not doc["reconciler"]:
        raise InputError("cases.json: reconciler names no user")
    if any(c.get("as") == "cnpg-operator" for c in cases) and (
            not isinstance(doc.get("cnpgOperator"), str) or not doc["cnpgOperator"]):
        raise InputError("cases.json: an as=cnpg-operator case, and cnpgOperator names no user")
    seen = set()
    for c in cases:
        cid = c.get("id")
        if not cid or cid in seen:
            raise InputError(f"cases.json: missing or duplicate id {cid!r}")
        seen.add(cid)
        if c.get("as") not in AS or c.get("op") not in OPS or c.get("expect") not in EXPECTS:
            raise InputError(f"cases.json: case {cid}: bad as/op/expect")
        if c.get("kind") not in KIND_PATHS:
            raise InputError(f"cases.json: case {cid}: unknown kind {c.get('kind')!r}")
        if c["op"] == "create" and not c.get("containers"):
            raise InputError(f"cases.json: case {cid}: a create needs containers")
        if c["op"] != "create" and not c.get("image"):
            raise InputError(f"cases.json: case {cid}: {c['op']} needs an image role")
        if c["op"] == "ephemeral" and c["kind"] != "Pod":
            raise InputError(f"cases.json: case {cid}: ephemeral containers exist only on Pods")
        for field, roles in (("containerNames", "containers"), ("initContainerNames", "initContainers")):
            names = c.get(field)
            if names is not None and (c["op"] != "create" or not isinstance(names, list)
                                      or len(names) != len(c.get(roles) or [])
                                      or not all(isinstance(n, str) and re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?", n)
                                                 for n in names)):
                raise InputError(f"cases.json: case {cid}: {field} must name each of its {roles}")
        names = container_names(c, "containers") + container_names(c, "initContainers")
        if len(set(names)) != len(names):
            raise InputError(f"cases.json: case {cid}: two containers share a name")
        reason_in = c.get("reasonIn")
        if reason_in is not None and (c["expect"] != "kyverno" or not isinstance(reason_in, dict) or not reason_in
                                      or not all(isinstance(n, str) and n and r in REASONS for n, r in reason_in.items())
                                      or set(reason_in) & set(c.get("admitIn") or [])):
            raise InputError(f"cases.json: case {cid}: reasonIn maps namespaces to reasons of a case that expects kyverno")
        admit_in = c.get("admitIn")
        if admit_in is not None and (c["expect"] != "kyverno" or not isinstance(admit_in, list) or not admit_in
                                     or not all(isinstance(n, str) and n for n in admit_in)):
            raise InputError(f"cases.json: case {cid}: admitIn lists namespaces of a case that expects kyverno")
        want = {"kyverno": REASONS, "rbac": ("forbidden",)}.get(c["expect"], (None,))
        if "reasons" in c or c.get("reason") not in want:
            raise InputError(f"cases.json: case {cid}: its one `reason` must be one of {want}")
    msgs = doc.get("messages")
    if (not isinstance(msgs, dict) or sorted(msgs) != sorted(RULE_REASONS)
            or not all(isinstance(m, str) and m for m in msgs.values())):
        raise InputError(f"cases.json: messages must map each of {RULE_REASONS} to its rule's validation message")
    if doc.get("canary") not in seen:
        raise InputError("cases.json: canary names no case")
    if not isinstance(doc.get("policies"), list) or not doc["policies"]:
        raise InputError("cases.json: no policies")
    return doc


def load_images(path: str) -> dict:
    """role -> reference, plus `unserved`: the roles this runner's registry does not serve."""
    with open(path, encoding="utf-8") as fh:
        images = json.load(fh)
    if not isinstance(images, dict):
        raise InputError("images: not an object")
    unserved = images.get("unserved", [])
    if not isinstance(unserved, list) or not all(isinstance(r, str) and images.get(r) for r in unserved):
        raise InputError("images: unserved must list roles that have a reference")
    if not all(isinstance(v, str) for k, v in images.items() if k not in ("unserved", "about")):
        raise InputError("images: every role maps to a string")
    return images


def unserved_refs(images: dict) -> set[str]:
    return {images[r] for r in images.get("unserved", [])}


def manifest_url(ref: str) -> tuple[str, str]:
    """(registry host, "/v2/<repository>/manifests/<digest or tag>"): the URL go-containerregistry fetches for
    `ref` (Docker Hub's names normalised as it does)."""
    name, _, digest = ref.partition("@")
    slash = name.rfind("/")
    if name.rfind(":") > slash:
        name, tag = name[:name.rfind(":")], name[name.rfind(":") + 1:]
    else:
        tag = "latest"
    host, _, repo = name.partition("/")
    if not repo or ("." not in host and ":" not in host and host != "localhost"):
        host, repo = "index.docker.io", name if "/" in name else f"library/{name}"
    return host, f"/v2/{repo}/manifests/{digest or tag}"


def missing_manifest(msg: str, refs) -> bool:
    """True only when `msg` reports the registry's manifest lookup of one of `refs` answered as not served."""
    for ref in refs:
        host, path = manifest_url(ref)
        if re.search(rf"\b(?:GET|HEAD) https?://{re.escape(host)}{re.escape(path)}: {MISSING_CODES}\b", msg):
            return True
    return False


def case_roles(case: dict) -> list[str]:
    roles = list(case.get("containers", [])) + list(case.get("initContainers", []))
    if case.get("image"):
        roles.append(case["image"])
    if case.get("annotate"):
        roles.append(case["annotate"])
    return roles


def resolve(case: dict, images: dict) -> tuple[dict | None, str | None, bool]:
    """(role->ref for this case, skip reason, isolated). A missing helper role (a signed image a runner
    does not have yet) is replaced by the unsigned image in a case that expects a refusal: the refusal
    is still checked, but no longer isolated to the case's subject. A refusal the stand-in alone draws
    (stand_in_reasons) proves nothing about the subject, so run() reports it unproven, never passed."""
    refs, isolated = {}, True
    for role in case_roles(case):
        ref = images.get(role) or ""
        if not ref:
            if case["expect"] != "admit" and role in HELPER_ROLES and images.get("unsigned"):
                ref, isolated = images["unsigned"], False
            else:
                return None, f"no {role} image on this runner", isolated
        refs[role] = ref
    return refs, None, isolated


def stand_in_reasons(images: dict, declared: set) -> set:
    """The Kyverno reasons the unsigned image standing in for a signed helper draws by itself: its signature
    rule, its own missing manifest when the runner declares it unserved, and a rule the runner cannot name."""
    return {"signature", None} | ({"missing-image"} if images.get("unsigned") in declared else set())


def obj_name(case_id: str) -> str:
    base = f"wbimg-{case_id}"[:52].rstrip("-")
    return f"{base}-{hashlib.sha256(case_id.encode()).hexdigest()[:6]}"


def container(name: str, image: str) -> dict:
    return {
        "name": name,
        "image": image,
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "runAsNonRoot": True,
            "runAsUser": 65532,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"cpu": "50m", "memory": "32Mi"}},
    }


def container_names(case: dict, roles: str) -> list[str]:
    """The names of the case's `roles` ("containers" or "initContainers"): its containerNames or initContainerNames,
    else c0, c1, ... and i0, i1, ..."""
    field = {"containers": "containerNames", "initContainers": "initContainerNames"}[roles]
    return case.get(field) or [f"{roles[0]}{i}" for i in range(len(case.get(roles) or []))]


def expected(case: dict, namespace: str) -> str:
    """The case's outcome in `namespace`: `admit` there if it is on the case's admitIn list, else its `expect`."""
    return "admit" if namespace in (case.get("admitIn") or []) else case["expect"]


def expected_reason(case: dict, namespace: str) -> str | None:
    """The case's one reason in `namespace`: none where it is admitted, its reasonIn entry for the namespace if any,
    else its `reason`."""
    if expected(case, namespace) == "admit":
        return None
    return (case.get("reasonIn") or {}).get(namespace, case.get("reason"))


def pod_template(case: dict, refs: dict, restart: str) -> dict:
    meta = {"labels": {"app.kubernetes.io/name": "wbimg-case", "wbimg/case": case["id"]}}
    if case.get("annotate"):
        meta["annotations"] = {"kyverno.io/verify-images": json.dumps({refs[case["annotate"]]: "pass"})}
    spec = {
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "priorityClassName": "workbricks-low",
        "restartPolicy": restart,
        "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [container(n, refs[r]) for n, r in zip(container_names(case, "containers"), case["containers"])],
    }
    if case.get("initContainers"):
        spec["initContainers"] = [container(n, refs[r]) for n, r in
                                  zip(container_names(case, "initContainers"), case["initContainers"])]
    return {"metadata": meta, "spec": spec}


def manifest(case: dict, refs: dict, namespace: str) -> dict:
    kind, name = case["kind"], obj_name(case["id"])
    api = KIND_PATHS[kind][0].replace("/apis/", "").replace("/api/", "")
    meta = {"name": name, "namespace": namespace, "labels": {"app.kubernetes.io/name": "wbimg-case"}}
    selector = {"matchLabels": {"wbimg/case": case["id"]}}
    if kind == "Pod":
        tpl = pod_template(case, refs, "Never")
        meta["labels"].update(tpl["metadata"]["labels"])
        if "annotations" in tpl["metadata"]:
            meta["annotations"] = tpl["metadata"]["annotations"]
        return {"apiVersion": api, "kind": kind, "metadata": meta, "spec": tpl["spec"]}
    if kind in ("Deployment", "DaemonSet"):
        spec = {"selector": selector, "template": pod_template(case, refs, "Always")}
        if kind == "Deployment":
            spec["replicas"] = 1
    elif kind == "StatefulSet":
        spec = {"selector": selector, "serviceName": name, "replicas": 1, "template": pod_template(case, refs, "Always")}
    elif kind == "Job":
        spec = {"backoffLimit": 0, "template": pod_template(case, refs, "Never")}
    else:  # CronJob
        spec = {"schedule": "0 0 1 1 *", "suspend": True,
                "jobTemplate": {"spec": {"backoffLimit": 0, "template": pod_template(case, refs, "Never")}}}
    return {"apiVersion": api, "kind": kind, "metadata": meta, "spec": spec}


class Api:
    def __init__(self, base: str | None):
        if base:
            self.base, self.token, self.ctx = base.rstrip("/"), None, None
        else:
            host, port = os.environ.get("KUBERNETES_SERVICE_HOST"), os.environ.get("KUBERNETES_SERVICE_PORT", "443")
            if not host:
                raise InputError("no --api and not in a pod (KUBERNETES_SERVICE_HOST unset)")
            if ":" in host:
                host = f"[{host}]"
            self.base = f"https://{host}:{port}"
            with open(f"{SA_DIR}/token", encoding="utf-8") as fh:
                self.token = fh.read().strip()
            self.ctx = ssl.create_default_context(cafile=f"{SA_DIR}/ca.crt")

    def call(self, method: str, path: str, body: dict | list | None = None, as_user: str | None = None,
             content_type: str = "application/json") -> tuple[int, dict]:
        req = urllib.request.Request(self.base + path, method=method)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", "workbricks-c1-images-test/1.0")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if as_user:
            req.add_header("Impersonate-User", as_user)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, data=data, context=self.ctx, timeout=60) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                return err.code, json.loads(raw)
            except ValueError:
                return err.code, {"message": raw.decode("utf-8", "replace")[:500]}
        except (urllib.error.URLError, OSError, TimeoutError) as err:
            return 0, {"message": f"transport: {err}"}


def rbac_expect(case: dict, namespace: str) -> tuple[str, str, str, str]:
    """(verb, resource, API group, namespace) of the request run_case() sends for `case`: what RBAC refuses."""
    prefix, plural = KIND_PATHS[case["kind"]]
    group = "" if prefix == "/api/v1" else prefix.split("/")[2]
    if case["op"] == "ephemeral":
        return "patch", f"{plural}/ephemeralcontainers", group, namespace
    return ("create" if case["op"] == "create" else "patch"), plural, group, namespace


def classify(code: int, body: dict, policies: list[str], as_user: str | None = None,
             unserved=(), messages: dict | None = None, rbac: tuple | None = None) -> tuple[str, str | None, str]:
    """`unserved`: the references of this request the runner's registry does not serve (missing_manifest);
    `messages`: token -> the policy rule's whole validation message; `rbac`: rbac_expect() of this request."""
    msg = str(body.get("message", ""))
    if 200 <= code < 300:
        return "admit", None, ""
    for p in policies:
        marker = f"Policy {p} failed: "
        if marker in msg:
            text = msg.split(marker, 1)[1]
            return "kyverno", next((t for t, m in (messages or {}).items() if text == m), None), msg
    if any(f"Policy {p} error:" in msg for p in policies):
        if missing_manifest(msg, unserved):
            return "kyverno", "missing-image", msg
        return "policy-error", None, msg
    # RBAC refused the impersonated user itself; a refused impersonation never reached its RBAC.
    if (code == 403 and body.get("reason") == "Forbidden" and as_user and f'User "{as_user}" cannot' in msg
            and "cannot impersonate" not in msg and "Policy " not in msg):
        exact = rbac and re.fullmatch(
            rf'{re.escape(rbac[1].split("/")[0])}(?: "[^"]+")? is forbidden: User "{re.escape(as_user)}" cannot '
            rf'{re.escape(rbac[0])} resource "{re.escape(rbac[1])}" in API group "{re.escape(rbac[2])}" in the '
            rf'namespace "{re.escape(rbac[3])}"', msg)
        return "rbac", ("forbidden" if exact else None), msg
    return "other", None, f"HTTP {code}: {msg}"


class Inconclusive(Exception):
    pass


def first_name(api: Api, kind: str, namespace: str, as_user: str | None) -> str | None:
    """The first object of `kind` in `namespace`; None only for a successful, empty list."""
    prefix, plural = KIND_PATHS[kind]
    code, body = api.call("GET", f"{prefix}/namespaces/{namespace}/{plural}?limit=50", as_user=as_user)
    if code != 200:
        raise Inconclusive(f"listing {plural} for the update target: HTTP {code}: {body.get('message', '')}")
    names = sorted(i["metadata"]["name"] for i in body.get("items", []))
    return names[0] if names else None


def run_case(api: Api, case: dict, refs: dict, namespace: str, as_user: str | None):
    kind = case["kind"]
    prefix, plural = KIND_PATHS[kind]
    base = f"{prefix}/namespaces/{namespace}/{plural}"
    if case["op"] == "create":
        return api.call("POST", f"{base}?dryRun=All&fieldManager=wbimg-test", manifest(case, refs, namespace), as_user)
    target = first_name(api, kind, namespace, as_user)
    image = refs[case["image"]]
    if case["op"] == "set-image":
        if not target:
            return None, f"no {kind} in {namespace} to update"
        path = "/spec/containers/0/image" if kind == "Pod" else "/spec/template/spec/containers/0/image"
        patch = [{"op": "replace", "path": path, "value": image}]
        return api.call("PATCH", f"{base}/{target}?dryRun=All&fieldManager=wbimg-test", patch, as_user,
                        "application/json-patch+json")
    # ephemeral: RBAC is decided before the object is looked up, so a refusal by RBAC needs no pod.
    if not target:
        if case["expect"] != "rbac":
            return None, f"no Pod in {namespace} to debug"
        target = "wbimg-no-such-pod"
    eph = container(f"dbg-{int(time.time() * 1000) % 100000}", image)
    eph.pop("resources")
    patch = {"spec": {"ephemeralContainers": [eph]}}
    return api.call("PATCH", f"{base}/{target}/ephemeralcontainers?dryRun=All&fieldManager=wbimg-test", patch,
                    as_user, "application/strategic-merge-patch+json")


def input_hashes(directory: str) -> dict:
    """sha256 of each INPUT_FILES file in `directory` (None when absent)."""
    out = {}
    for name in INPUT_FILES:
        try:
            with open(os.path.join(directory, name), "rb") as fh:
                out[name] = hashlib.sha256(fh.read()).hexdigest()
        except FileNotFoundError:
            out[name] = None
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cases", required=True)
    ap.add_argument("--images", required=True, help="JSON object: image role -> reference")
    ap.add_argument("--namespace", required=True)
    ap.add_argument("--api", help="API base URL (kubectl proxy); default: in-cluster")
    ap.add_argument("--admin", action="store_true", help="run as=admin cases too (requests without impersonation)")
    ap.add_argument("--check-reasons", action="store_true")
    ap.add_argument("--wait-seconds", type=int, default=180, help="wait this long for the canary to be refused")
    ap.add_argument("--runner", default="live")
    ap.add_argument("--out", help="also write the RESULT object here")
    args = ap.parse_args(argv)
    try:
        doc = load_cases(args.cases)
        images = load_images(args.images)
        api = Api(args.api)
    except (InputError, OSError, ValueError) as err:
        print(f"ERROR {err}", file=sys.stderr)
        return 2
    policies, reconciler, unserved = doc["policies"], doc["reconciler"], unserved_refs(images)
    users = {"reconciler": reconciler, "admin": None, "cnpg-operator": doc.get("cnpgOperator")}
    messages = doc["messages"]
    by_id = {c["id"]: c for c in doc["cases"]}

    # Wait until Kyverno refuses the canary (Flux applies the policies first, but Kyverno may still be compiling
    # them). The canary's own unserved references count, as in its case: a missing manifest is the policy at work.
    canary = by_id[doc["canary"]]
    crefs, cskip, _ = resolve(canary, images)
    deadline, waited = time.monotonic() + args.wait_seconds, 0
    while crefs and not cskip:
        try:
            code, body = run_case(api, canary, crefs, args.namespace, reconciler)
        except Inconclusive:
            code, body = 0, {}
        if (classify(code, body, policies, reconciler, set(crefs.values()) & unserved, messages)[0] == "kyverno"
                or time.monotonic() > deadline):
            break
        waited += 5
        time.sleep(5)

    results = []
    for case in doc["cases"]:
        want = expected(case, args.namespace)
        reason_want = expected_reason(case, args.namespace)
        rec = {"id": case["id"], "as": case["as"], "op": case["op"], "kind": case["kind"], "expect": want}
        if case["as"] in KIND_ONLY and not args.admin:
            rec.update(status="skip", why=KIND_ONLY[case["as"]])
        else:
            refs, skip, isolated = resolve(dict(case, expect=want), images)
            if skip:
                rec.update(status="skip", why=skip)
            else:
                as_user = users[case["as"]]
                try:
                    out = run_case(api, case, refs, args.namespace, as_user)
                except Inconclusive as err:
                    out = None
                    rec.update(status="fail", outcome="other", reason=None, isolated=isolated, message=str(err))
                if out is not None and out[0] is None:
                    rec.update(status="skip", why=out[1])
                elif out is not None:
                    declared = set(refs.values()) & unserved
                    outcome, reason, msg = classify(out[0], out[1], policies, as_user, declared, messages,
                                                    rbac_expect(case, args.namespace))
                    ok, status = outcome == want, None
                    if ok and reason == "missing-image":
                        # Only an image the registry is known not to serve may be refused by its absence.
                        ok = bool(declared)
                    if ok and args.check_reasons and reason != reason_want:
                        ok = False
                        if reason == "missing-image" and reason_want in RULE_REASONS:
                            status = "skip"  # Kyverno never reached the rule: the refusal is proven, the rule is not
                            rec["why"] = (f"reason {reason_want} unprovable on this runner: refused for the missing "
                                          f"image of a declared-unserved reference")
                    elif ok and args.check_reasons and outcome == "kyverno" and declared and reason != "missing-image":
                        ok = False  # a rule ran, so Kyverno fetched it: the `unserved` declaration is stale
                        msg = f"a declared unserved reference was evaluated by a rule (stale `unserved`): {msg}"
                    if ok and not isolated and outcome == "kyverno" and reason in stand_in_reasons(images, declared):
                        ok, status = False, "skip"  # the stand-in alone draws it: the subject's check is not shown
                        rec["why"] = (f"reason {reason_want} unprovable on this runner: a signed helper fell "
                                      f"back to the unsigned image, which alone is refused this way ({reason}); "
                                      f"needs a signed helper image")
                    rec.update(status=status or ("pass" if ok else "fail"), outcome=outcome, reason=reason,
                               isolated=isolated, message=msg)  # whole: nothing else keeps it
        results.append(rec)
        print("CASE " + json.dumps(rec, sort_keys=True), flush=True)

    summary = {s: sum(1 for r in results if r["status"] == s) for s in ("pass", "fail", "skip")}
    result = {"runner": args.runner, "namespace": args.namespace, "policies": policies, "canary_wait_s": waited,
              "reasons_checked": args.check_reasons, "summary": summary, "ok": summary["fail"] == 0,
              "reasons_unproven": [r["id"] for r in results if "unprovable" in r.get("why", "")],
              "inputs": input_hashes(os.path.dirname(os.path.abspath(args.cases))), "cases": results}
    print("RESULT " + json.dumps(result, sort_keys=True), flush=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2, sort_keys=True)
    return 0 if result["ok"] else 1


def kind_gate(runs: dict[str, dict], doc: dict, expected: list[str]) -> list[str]:
    """The kind harness's verdict over its runs (`job-*` in-cluster, `host-*` from the host), keyed by name:
    what is wrong (empty = every required case ran and passed). Not just each run's `ok` (zero failures): every
    case of the list ran, isolated to its subject, with its reason checked (every run: the Jobs and the host runs
    pass --check-reasons); the host runs (--admin) skipped nothing; the in-cluster Jobs skipped only the kind-only
    cases (as=admin, as=cnpg-operator; so no reason is unprovable on kind)."""
    problems, ids = [], [c["id"] for c in doc["cases"]]
    kind_only = {c["id"]: KIND_ONLY[c["as"]] for c in doc["cases"] if c["as"] in KIND_ONLY}
    if sorted(runs) != sorted(expected):
        problems.append(f"runs: {sorted(runs)} is not {sorted(expected)}")
    for name, run in sorted(runs.items()):
        host = name.startswith("host-")
        if not run.get("ok"):
            problems.append(f"{name}: not ok")
        if [c.get("id") for c in run.get("cases", [])] != ids:
            problems.append(f"{name}: does not hold every case of the list, in order")
        if run.get("reasons_checked") is not True:
            problems.append(f"{name}: reasons not checked")
        for c in run.get("cases", []):
            if c.get("status") == "skip":
                if host or c.get("id") not in kind_only or c.get("why") != kind_only[c.get("id")]:
                    problems.append(f"{name}: {c.get('id')} skipped ({c.get('why')})")
            elif c.get("status") != "pass":
                problems.append(f"{name}: {c.get('id')} {c.get('status')}")
            elif c.get("isolated") is not True:
                problems.append(f"{name}: {c.get('id')} not isolated")
    return problems



def fail_closed(code: int, body: dict, policy: str, registry: str) -> str | None:
    """The kind harness's verdict on one write probed while the registry is stopped: `policy-error` when the API
    server refused it because `policy`'s own webhook denied it with "Policy <policy> error:" naming `registry`
    (and no registry answer), `webhook-timeout` when the API server gave up on that webhook (failurePolicy Fail),
    else None. Never an answer the API server did not give (a transport failure, a proxy's page), a missing
    object, another webhook's or policy's refusal, or an admit."""
    msg = str(body.get("message", ""))
    if not 400 <= code < 600 or body.get("kind") != "Status" or body.get("code") != code:
        return None
    hook, pol = rf'"[^"]*-{re.escape(policy)}"', re.escape(policy)
    if re.search(rf"\badmission webhook {hook} denied the request: Policy {pol} error: ", msg):
        if registry in msg and not re.search(MISSING_CODES, msg):
            return "policy-error"
        return None
    if (code == 500 and re.search(rf"\bfailed calling webhook {hook}: failed to call webhook: ", msg)
            and re.search(r"context deadline exceeded|Client\.Timeout exceeded", msg)):
        return "webhook-timeout"
    return None


def cnpg_trust(policy: dict) -> tuple[list[str] | None, str | None]:
    """(cnpgImages, the operator's requester string) as `policy` (an ImageValidatingPolicy object) holds them in its
    variables cnpgImages (a CEL list of single-quoted strings) and cnpgWrite; None for what it does not hold."""
    variables = policy_variables(policy)
    found = CNPG_REQUESTER.findall(variables.get("cnpgWrite", ""))
    return cel_strings(variables.get("cnpgImages", "")) or None, (found[0] if len(found) == 1 else None)


def policy_variables(policy: dict) -> dict:
    return {v.get("name"): v.get("expression", "") for v in (policy or {}).get("spec", {}).get("variables") or []}


def cel_strings(expression: str) -> list[str] | None:
    """The strings of a CEL list of single-quoted strings without escapes ("[]" is []); None for anything else."""
    m = re.fullmatch(r"\s*\[\s*(?:((?:'[^'\\]*'\s*,\s*)*'[^'\\]*')\s*,?\s*)?\]\s*", expression or "")
    if not m:
        return None
    return re.findall(r"'([^']*)'", m.group(1)) if m.group(1) else []


def digest_pattern(policy: dict) -> str | None:
    """The unit pattern of `policy`'s [digest] rule (the one `i.matches('...')` in its validations), CEL-unescaped."""
    found = [m for v in (policy or {}).get("spec", {}).get("validations") or []
             for m in re.findall(r"i\.matches\('((?:[^'\\]|\\.)*)'\)", v.get("expression", ""))]
    return re.sub(r"\\(.)", r"\1", found[0]) if len(found) == 1 else None


def template_refused(template: dict, policy: dict) -> list[str] | None:
    """What `policy`'s [annotation] and [digest] rules refuse in a pod template (a ReplicaSet's spec.template), as in a
    pod the replicaset-controller creates from it in CNPG_DATA, re-evaluated here from the live policy's own variables
    and pattern:
    the kyverno.io/verify-images annotation, and every container, initContainer and ephemeralContainer image that
    neither matches the unit pattern nor is on `allowlist`, except an initContainer `bootstrap-controller` whose image
    is on `cnpgImages` (cnpgWrite holds for that write). [] = admitted; None when the policy's allowlist, cnpgImages
    or pattern is unreadable. The [signature] rule is not re-evaluated: it needs the registry, and it never selects
    the CloudNativePG image."""
    variables = policy_variables(policy)
    allow, cnpg, pattern = cel_strings(variables.get("allowlist", "")), cel_strings(
        variables.get("cnpgImages", "")), digest_pattern(policy)
    if allow is None or cnpg is None or pattern is None:
        return None
    spec = (template or {}).get("spec") or {}
    images = [c.get("image") for c in spec.get("containers") or []]
    images += [c.get("image") for c in spec.get("initContainers") or []
               if not (c.get("name") == "bootstrap-controller" and c.get("image") in cnpg)]
    images += [c.get("image") for c in spec.get("ephemeralContainers") or []]
    refused = sorted({str(i) for i in images if not (isinstance(i, str) and (re.search(pattern, i) or i in allow))})
    if "kyverno.io/verify-images" in (((template or {}).get("metadata") or {}).get("annotations") or {}):
        refused.insert(0, "the annotation kyverno.io/verify-images")
    return refused


def k8s_time(value) -> datetime.datetime | None:
    """A metadata.creationTimestamp (RFC 3339, seconds, UTC: '2026-12-26T12:00:00Z') as an aware datetime, else None."""
    try:
        return datetime.datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def guard_since(policy: dict | None, binding: dict | None) -> tuple[datetime.datetime | None, list[str]]:
    """(the time from which the ReplicaSet guard (policy/replicaset-guard.yaml: GUARD, the ValidatingAdmissionPolicy
    and its binding, as `kubectl get -o json` returns them) has enforced, what is wrong). It enforces only if both
    exist, the binding is validationActions [Deny] for that policy with nothing narrowing it (no paramRef, no
    matchResources rules or selectors), and the policy is failurePolicy Fail with its current generation type-checked
    and no expression warnings. It has enforced at the earliest GUARD_SETTLE_SECONDS after the later creationTimestamp
    of the two (the API server enforces a new policy once its informer has it); a re-created guard moves that time
    forward, so a ReplicaSet made while it was gone predates it."""
    problems = []
    if not policy or not binding:
        return None, [f"the ReplicaSet guard {GUARD}: its ValidatingAdmissionPolicy or binding was not read"]
    pmeta, bmeta = policy.get("metadata") or {}, binding.get("metadata") or {}
    pspec, bspec = policy.get("spec") or {}, binding.get("spec") or {}
    if pmeta.get("name") != GUARD or bmeta.get("name") != GUARD:
        problems.append(f"the ReplicaSet guard: read {pmeta.get('name')!r} and {bmeta.get('name')!r}, not {GUARD!r}")
    if bspec.get("policyName") != GUARD or bspec.get("validationActions") != ["Deny"]:
        problems.append(f"the ReplicaSet guard's binding: policyName {bspec.get('policyName')!r}, validationActions "
                        f"{bspec.get('validationActions')!r}, not {GUARD!r} and ['Deny']")
    match = bspec.get("matchResources") or {}
    if bspec.get("paramRef") or match.get("resourceRules") or match.get("excludeResourceRules") or any(
            (match.get(s) or {}) != {} for s in ("namespaceSelector", "objectSelector")):
        problems.append("the ReplicaSet guard's binding: narrowed (paramRef or matchResources)")
    if pspec.get("failurePolicy") != "Fail":
        problems.append(f"the ReplicaSet guard: failurePolicy {pspec.get('failurePolicy')!r}, not 'Fail'")
    status = policy.get("status") or {}
    if status.get("observedGeneration") != pmeta.get("generation") or (status.get("typeChecking") or {}).get(
            "expressionWarnings"):
        problems.append("the ReplicaSet guard: its current generation is not type-checked, or has expression warnings")
    created = [k8s_time(pmeta.get("creationTimestamp")), k8s_time(bmeta.get("creationTimestamp"))]
    if None in created:
        return None, problems + ["the ReplicaSet guard: no creationTimestamp on its policy or binding"]
    return max(created) + datetime.timedelta(seconds=GUARD_SETTLE_SECONDS), problems


def carries_bootstrap(template: dict | None) -> bool:
    """The guard's carriesBootstrap: an initContainer named bootstrap-controller in a pod template."""
    return any(c.get("name") == "bootstrap-controller"
               for c in ((template or {}).get("spec") or {}).get("initContainers") or [])


def replicaset_gate(replicasets: list | None, guard_policy: dict | None, guard_binding: dict | None,
                    policy: dict | None) -> list[str]:
    """The ReplicaSets of CNPG_DATA (the items of `kubectl get replicasets`) and the ReplicaSet guard (its policy and
    binding), for the bootstrap-controller exception: what is wrong. The Pod clause trusts the replicaset-controller's
    pods, so a ReplicaSet there that carries bootstrap-controller must have met the guard, which admits it only from
    the deployment-controller. An ownerReference proves nothing (review of #2732: whoever wrote a ReplicaSet before
    the guard could set a real Deployment's name and uid), so the provenance is time: the guard enforces (guard_since),
    and every ReplicaSet carrying the init container, also one scaled to 0 (a /scale request does not reach the guard),
    was created after it began to (none on the first run: the expected state). A ReplicaSet without it raises no such
    question (its pods get no exception). And every one with replicas (spec or status) above 0 has a template that
    `policy` (workbricks-c1-images, the pods policy) still admits (template_refused): one that it refuses has been left a
    value the policy no longer admits (a cnpgImages string, an allowlist digest), so the replicaset-controller's next
    pod for it is refused and its pods are not replaced (docs/runbooks/workbricks-cell.md: retire a value only after
    every ReplicaSet carrying it has scaled to 0)."""
    since, problems = guard_since(guard_policy, guard_binding)
    if replicasets is None:
        return problems + [f"{CNPG_DATA}: its ReplicaSets were not read"]
    for rs in sorted(replicasets, key=lambda r: str(r.get("metadata", {}).get("name"))):
        meta = rs.get("metadata", {})
        name = f"replicaset {CNPG_DATA}/{meta.get('name')}"
        if meta.get("namespace") != CNPG_DATA:
            problems.append(f"{name}: read from namespace {meta.get('namespace')!r}")
            continue
        template = (rs.get("spec") or {}).get("template")
        created = k8s_time(meta.get("creationTimestamp"))
        if carries_bootstrap(template) and (since is None or created is None or created <= since):
            problems.append(f"{name}: carries bootstrap-controller and was created {meta.get('creationTimestamp')!r}, "
                            f"not after the ReplicaSet guard enforced ({since.isoformat() if since else 'unknown'}): it "
                            "never met the guard, so the exception would trust pods nobody checked; delete it (by hand, "
                            "reviewed), or keep the cell suspended")
            continue
        replicas = max(int((rs.get("spec") or {}).get("replicas", 1) or 0), int((rs.get("status") or {}).get(
            "replicas") or 0))
        refused = template_refused(template, policy) if replicas > 0 else []
        if refused is None:
            problems.append(f"{name}: not re-evaluated, workbricks-c1-images' allowlist, cnpgImages or [digest] "
                            "pattern is unreadable")
        elif refused:
            problems.append(f"{name}: {replicas} replicas, its template carries {', '.join(refused)}, which "
                            "workbricks-c1-images no longer admits: no new pod of it is admitted (restore the value "
                            "until it has scaled to 0)")
    return problems


def operator_identity(deployment: dict) -> tuple[str | None, str | None]:
    """(OPERATOR_IMAGE_NAME, the requester string of its ServiceAccount) of CloudNativePG's operator Deployment:
    the value of that env var on its one container that sets it, and system:serviceaccount:<namespace>:<name>."""
    meta, pod = (deployment or {}).get("metadata", {}), (deployment or {}).get("spec", {}).get("template", {}).get("spec", {})
    values = [e.get("value") for c in pod.get("containers") or [] for e in c.get("env") or []
              if e.get("name") == "OPERATOR_IMAGE_NAME"]
    sa = pod.get("serviceAccountName") or "default"
    return (values[0] if len(values) == 1 else None), (f"system:serviceaccount:{meta.get('namespace')}:{sa}"
                                                       if meta.get("namespace") else None)


def cnpg_extra(policies: dict, operator: dict | None) -> list[str]:
    """The strings on the live policies' cnpgImages other than the live operator's OPERATOR_IMAGE_NAME: an upgrade's
    old string still admitted (docs/runbooks/workbricks-cell.md: remove it once nothing names it). Not a failure."""
    image, _ = operator_identity(operator)
    return sorted({i for p in (policies or {}).values() for i in (cnpg_trust(p)[0] or []) if i != image})


def condition(obj: dict, kind: str) -> bool:
    return any(c.get("type") == kind and c.get("status") == "True" for c in obj.get("status", {}).get("conditions", []))


def live_gate(kustomizations: dict, policies: dict, jobs: dict, revision: str, expected: dict,
              require_pass=(), operator: dict | None = None, data: tuple | None = None) -> list[str]:
    """The operator's live gate (docs/runbooks/workbricks-cell.md) over what live_gate.py read: what is wrong (empty
    = verified at `revision`, the intended main commit). Each of LIVE_UNITS (name -> Flux Kustomization: the
    policies' unit and the Jobs' unit) is Ready for its current generation with lastAppliedRevision at `revision`;
    both policies (name -> object) are ready; each of LIVE_JOBS (name -> (Job, its RESULT or None)) is Complete with
    an ok RESULT, reasons checked, whose `inputs` equal `expected` (file -> sha256 at `revision`), so the Jobs tested
    the files that revision holds. `require_pass` (the REGISTRY_* step: REGISTRY_PASS): each of these cases PASSED
    in every Job (a skip, an unprovable reason, is not enough), and both policies enforce (validationActions Deny).
    `operator`: CloudNativePG's operator Deployment (CNPG_OPERATOR): its OPERATOR_IMAGE_NAME is on each policy's
    cnpgImages and its ServiceAccount is each policy's operator requester (cnpg_trust), so the exception names the
    operator that runs. `data`: (the ReplicaSets of CNPG_DATA, the ReplicaSet guard's ValidatingAdmissionPolicy, its
    binding), checked by replicaset_gate (ADR 0051, decision 3 as amended: the exception may be relied on only once
    that check passes)."""
    problems = []
    if not re.fullmatch(r"[0-9a-f]{40}", revision or ""):
        return [f"revision {revision!r} is not a full commit id"]
    if sorted(expected) != sorted(INPUT_FILES) or not all(expected.values()):
        problems.append(f"expected hashes: {sorted(k for k, v in expected.items() if v)} is not {sorted(INPUT_FILES)}")
    if sorted(kustomizations) != sorted(LIVE_UNITS):
        problems.append(f"kustomizations: {sorted(kustomizations)} is not {sorted(LIVE_UNITS)}")
    for unit, kustomization in sorted(kustomizations.items()):
        kustomization = kustomization or {}
        st = kustomization.get("status", {})
        if not condition(kustomization, "Ready"):
            problems.append(f"kustomization {unit}: not Ready")
        if st.get("observedGeneration") != kustomization.get("metadata", {}).get("generation"):
            problems.append(f"kustomization {unit}: status is not for its current generation")
        applied = st.get("lastAppliedRevision") or ""
        if not re.fullmatch(rf"[^@]+@sha1:{revision}", applied):
            problems.append(f"kustomization {unit}: lastAppliedRevision {applied!r} is not {revision}")
    for name in ("workbricks-c1-images", "workbricks-c1-images-ephemeral"):
        ready = (policies.get(name) or {}).get("status", {}).get("conditionStatus", {}).get("ready")
        if ready is not True:
            problems.append(f"policy {name}: not ready ({ready!r})")
        actions = (policies.get(name) or {}).get("spec", {}).get("validationActions")
        if require_pass and actions != ["Deny"]:
            problems.append(f"policy {name}: validationActions {actions!r} is not [Deny]")
        image, requester = operator_identity(operator)
        images, want = cnpg_trust(policies.get(name))
        if not image or image not in (images or []):
            problems.append(f"policy {name}: the operator's OPERATOR_IMAGE_NAME {image!r} is not on cnpgImages {images!r}")
        if not requester or requester != want:
            problems.append(f"policy {name}: the operator's ServiceAccount {requester!r} is not its requester {want!r}")
    if sorted(jobs) != sorted(LIVE_JOBS):
        problems.append(f"jobs: {sorted(jobs)} is not {sorted(LIVE_JOBS)}")
    for name, (job, result) in sorted(jobs.items()):
        if not condition(job or {}, "Complete"):
            problems.append(f"{name}: not Complete")
        if not result:
            problems.append(f"{name}: no RESULT")
            continue
        if result.get("ok") is not True or (result.get("summary") or {}).get("fail") != 0:
            problems.append(f"{name}: RESULT not ok")
        if result.get("reasons_checked") is not True:
            problems.append(f"{name}: RESULT did not check the denial reasons")
        status = {c.get("id"): c.get("status") for c in result.get("cases") or []}
        for cid in require_pass:
            if status.get(cid) != "pass":
                problems.append(f"{name}: {cid} is {status.get(cid) or 'absent'}, not pass")
        for f in INPUT_FILES:
            if (result.get("inputs") or {}).get(f) != expected.get(f):
                problems.append(f"{name}: tested {f} sha256 {(result.get('inputs') or {}).get(f)}, not the one at {revision}")
    replicasets, guard_policy, guard_binding = data if data is not None else (None, None, None)
    return problems + replicaset_gate(replicasets, guard_policy, guard_binding, policies.get("workbricks-c1-images"))

if __name__ == "__main__":
    sys.exit(main())
