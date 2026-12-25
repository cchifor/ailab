#!/usr/bin/env python3
"""The live gate of the Workbricks cell's image admission (ADR 0051; docs/runbooks/workbricks-cell.md), read-only.

    live_gate.py --revision <the intended main commit, 40 hex> [--context admin@ai] [--repo <ailab checkout>]
                 [--require-pass <case,case,...>]

Reads, with kubectl: the workbricks-c1-images Flux Kustomization (the policies) and the workbricks-release one
(it ships the Jobs), both ImageValidatingPolicies, and the three negative-test Jobs with the RESULT line of each
one's log; with git: the sha256 of the files the Jobs mount (admission_cases.INPUT_FILES, from SOURCES) as they are
at --revision. admission_cases.live_gate() decides: both Kustomizations Ready with lastAppliedRevision at
--revision, both policies ready, every Job Complete with an ok RESULT, reasons checked, whose `inputs` equal those hashes; with --require-pass
(the REGISTRY_* step: unsigned-digest,statefulset-unsigned,daemonset-unsigned) each named case PASSED in every Job,
not skipped, and both policies are in Deny mode. Prints each problem, or OK. Exit 0 when verified, 1 when not, 2 when a read failed.
This is not run in the cluster (the Jobs' ConfigMap does not carry it). Stdlib only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import admission_cases as ac  # noqa: E402

UNIT_PATH = "kubernetes/apps/infrastructure/workbricks-c1-images"
# Each file the Jobs mount (its ConfigMap key) -> its path in the repository: kustomization.yaml's generator.
SOURCES = {"admission_cases.py": f"{UNIT_PATH}/admission_cases.py", "cases.json": f"{UNIT_PATH}/cases.json",
           "image-policy.yaml": f"{UNIT_PATH}/policy/image-policy.yaml",
           "live-images.json": f"{UNIT_PATH}/live-images.json"}
POLICIES = ("workbricks-c1-images", "workbricks-c1-images-ephemeral")


class ReadError(Exception):
    pass


def run(argv: list[str]) -> bytes:
    try:
        return subprocess.run(argv, check=True, capture_output=True, timeout=120).stdout
    except (OSError, subprocess.SubprocessError) as err:
        detail = getattr(err, "stderr", b"") or b""
        raise ReadError(f"{' '.join(argv[:6])}: {err} {detail.decode('utf-8', 'replace')[:300]}") from err


def collect(runner, context: str, revision: str, repo: str):
    """(kustomizations, policies, jobs, expected) for admission_cases.live_gate(); `runner(argv) -> stdout bytes`."""
    k = ["kubectl", "--context", context]
    kust = {u: json.loads(runner(k + ["-n", "flux-system", "get", "kustomizations.kustomize.toolkit.fluxcd.io", u,
                                      "-o", "json"]))
            for u in ac.LIVE_UNITS}
    policies = {p: json.loads(runner(k + ["get", "imagevalidatingpolicies.policies.kyverno.io", p, "-o", "json"]))
                for p in POLICIES}
    jobs = {}
    for name in ac.LIVE_JOBS:
        job = json.loads(runner(k + ["-n", "workbricks-release", "get", "job", name, "-o", "json"]))
        lines = [ln for ln in runner(k + ["-n", "workbricks-release", "logs", f"job/{name}"]).decode(
            "utf-8", "replace").splitlines() if ln.startswith("RESULT ")]
        jobs[name] = (job, json.loads(lines[-1][len("RESULT "):]) if lines else None)
    expected = {f: hashlib.sha256(runner(["git", "-C", repo, "show", f"{revision}:{SOURCES[f]}"])).hexdigest()
                for f in ac.INPUT_FILES}
    return kust, policies, jobs, expected


def main(argv: list[str] | None = None, runner=run) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--revision", required=True, help="the intended main commit (full 40-hex id)")
    ap.add_argument("--context", default="admin@ai")
    ap.add_argument("--repo", default=os.path.abspath(os.path.join(HERE, "../../../..")))
    ap.add_argument("--require-pass", default="", help="comma-separated case ids that must PASS in every Job")
    args = ap.parse_args(argv)
    problems = [f"revision {args.revision!r} is not a full commit id"]
    try:
        if re.fullmatch(r"[0-9a-f]{40}", args.revision):  # read the cluster and the repository only then
            kust, policies, jobs, expected = collect(runner, args.context, args.revision, args.repo)
            problems = ac.live_gate(kust, policies, jobs, args.revision, expected,
                                    [c for c in args.require_pass.split(",") if c])
    except (ReadError, ValueError) as err:
        print(f"ERROR {err}", file=sys.stderr)
        return 2
    for p in problems:
        print(f"GATE: {p}")
    if not problems:
        print(f"OK: workbricks-c1-images verified live at {args.revision}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
