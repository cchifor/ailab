#!/usr/bin/env python3
"""Run the Workbricks cell's image admission cases (cases.json) against one namespace (ADR 0051).

Every request is a server-side DRY RUN (dryRun=All): nothing is ever stored. Two runners use this file:
  * the negative-test Jobs (negative-tests.yaml): in-cluster, as ServiceAccount
    workbricks-release/workbricks-c1-images-test, which may only impersonate
    flux-system/workbricks-c1-reconciler; `as: admin` cases are skipped there;
  * scripts/tests/test-workbricks-c1-images-kind.sh: through `kubectl proxy` on a kind cluster, with
    --admin (requests without impersonation are cluster-admin) and --check-reasons.

Outcomes: `admit` (2xx), `kyverno` (refused by one of the case list's `policies`: "Policy <name> failed: ..."
or, for an image the registry does not serve, "Policy <name> error: ..."), `rbac` (403 Forbidden before admission),
`other` (anything else: an inconclusive answer is a FAILURE, never a pass). A case passes only when
its outcome is its `expect`; with --check-reasons a `kyverno` refusal must also carry one of the case's
`reasons` (the [token] in the policy's validation message). One `CASE {json}` line per case, then
`RESULT {json}`. Exit 0 when no case failed, 1 when one did, 2 on a usage or input error.
Stdlib only.
"""
from __future__ import annotations

import argparse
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
REASON_RE = re.compile(r"\[(annotation|digest|signature)\]")


class InputError(Exception):
    pass


def load_cases(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    cases = doc.get("cases")
    if not isinstance(cases, list) or not cases:
        raise InputError("cases.json: no cases")
    seen = set()
    for c in cases:
        cid = c.get("id")
        if not cid or cid in seen:
            raise InputError(f"cases.json: missing or duplicate id {cid!r}")
        seen.add(cid)
        if c.get("as") not in ("reconciler", "admin") or c.get("op") not in OPS or c.get("expect") not in EXPECTS:
            raise InputError(f"cases.json: case {cid}: bad as/op/expect")
        if c.get("kind") not in KIND_PATHS:
            raise InputError(f"cases.json: case {cid}: unknown kind {c.get('kind')!r}")
        if c["op"] == "create" and not c.get("containers"):
            raise InputError(f"cases.json: case {cid}: a create needs containers")
        if c["op"] != "create" and not c.get("image"):
            raise InputError(f"cases.json: case {cid}: {c['op']} needs an image role")
        if c["op"] == "ephemeral" and c["kind"] != "Pod":
            raise InputError(f"cases.json: case {cid}: ephemeral containers exist only on Pods")
        if c["expect"] == "kyverno" and not c.get("reasons"):
            raise InputError(f"cases.json: case {cid}: a kyverno refusal names its reasons")
    if doc.get("canary") not in seen:
        raise InputError("cases.json: canary names no case")
    if not isinstance(doc.get("policies"), list) or not doc["policies"]:
        raise InputError("cases.json: no policies")
    return doc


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
    is still checked, but no longer isolated to the case's subject, so its reason is not checked."""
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
        "containers": [container(f"c{i}", refs[r]) for i, r in enumerate(case["containers"])],
    }
    if case.get("initContainers"):
        spec["initContainers"] = [container(f"i{i}", refs[r]) for i, r in enumerate(case["initContainers"])]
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


def classify(code: int, body: dict, policies: list[str]) -> tuple[str, str | None, str]:
    msg = str(body.get("message", ""))
    if 200 <= code < 300:
        return "admit", None, ""
    if any(f"Policy {p} failed:" in msg for p in policies):
        m = REASON_RE.search(msg)
        return "kyverno", (m.group(1) if m else None), msg
    if any(f"Policy {p} error:" in msg for p in policies):
        return "kyverno", "fetch-error", msg
    if code == 403 and body.get("reason") == "Forbidden" and "cannot" in msg and "Policy " not in msg:
        return "rbac", None, msg
    return "other", None, f"HTTP {code}: {msg}"


def first_name(api: Api, kind: str, namespace: str, as_user: str | None) -> str | None:
    prefix, plural = KIND_PATHS[kind]
    code, body = api.call("GET", f"{prefix}/namespaces/{namespace}/{plural}?limit=50", as_user=as_user)
    if code != 200:
        return None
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
        with open(args.images, encoding="utf-8") as fh:
            images = json.load(fh)
        if not isinstance(images, dict):
            raise InputError("images: not an object")
        api = Api(args.api)
    except (InputError, OSError, ValueError) as err:
        print(f"ERROR {err}", file=sys.stderr)
        return 2
    policies, reconciler = doc["policies"], doc["reconciler"]
    by_id = {c["id"]: c for c in doc["cases"]}

    # The policy and this Job reach the cluster in one Flux apply: wait until Kyverno refuses the canary.
    canary = by_id[doc["canary"]]
    crefs, cskip, _ = resolve(canary, images)
    deadline, waited = time.monotonic() + args.wait_seconds, 0
    while crefs and not cskip:
        code, body = run_case(api, canary, crefs, args.namespace, reconciler)
        if classify(code, body, policies)[0] == "kyverno" or time.monotonic() > deadline:
            break
        waited += 5
        time.sleep(5)

    results = []
    for case in doc["cases"]:
        rec = {"id": case["id"], "as": case["as"], "op": case["op"], "kind": case["kind"], "expect": case["expect"]}
        if case["as"] == "admin" and not args.admin:
            rec.update(status="skip", why="as=admin runs on the kind cluster only")
        else:
            refs, skip, isolated = resolve(case, images)
            if skip:
                rec.update(status="skip", why=skip)
            else:
                as_user = reconciler if case["as"] == "reconciler" else None
                out = run_case(api, case, refs, args.namespace, as_user)
                if out[0] is None:
                    rec.update(status="skip", why=out[1])
                else:
                    outcome, reason, msg = classify(out[0], out[1], policies)
                    ok = outcome == case["expect"]
                    if ok and outcome == "kyverno" and args.check_reasons and isolated:
                        ok = reason in case["reasons"]
                    rec.update(status="pass" if ok else "fail", outcome=outcome, reason=reason,
                               isolated=isolated, message=msg[:400])
        results.append(rec)
        print("CASE " + json.dumps(rec, sort_keys=True), flush=True)

    summary = {s: sum(1 for r in results if r["status"] == s) for s in ("pass", "fail", "skip")}
    result = {"runner": args.runner, "namespace": args.namespace, "policies": policies, "canary_wait_s": waited,
              "reasons_checked": args.check_reasons, "summary": summary, "ok": summary["fail"] == 0,
              "cases": results}
    print("RESULT " + json.dumps(result, sort_keys=True), flush=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2, sort_keys=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
