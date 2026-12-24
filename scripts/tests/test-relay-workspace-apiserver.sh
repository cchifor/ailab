#!/bin/bash
# The relay-workspace StorageClass, its reaper and its PV guards against a REAL kube-apiserver and
# kube-controller-manager (v1.35.9) and the cluster's local-path-provisioner (v0.0.39 by its live digest):
# scripts/tests/relay-workspace-apiserver/ (compose.yaml, init.sh, driver.py; the checks are listed in driver.py).
# The CEL in the two ValidatingAdmissionPolicies is type-checked by that apiserver and every allow/deny is
# decided by it; the provisioner runs the committed config.json. About 90 s. Requires docker (and PyPI for
# PyYAML in the driver). Exit non-zero on the first broken expectation; the stack is always removed.
set -euo pipefail
command -v docker >/dev/null 2>&1 || { echo "no docker — failing closed rather than skipping" >&2; exit 1; }
COMPOSE_FILE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/relay-workspace-apiserver/compose.yaml"
if command -v cygpath >/dev/null 2>&1; then COMPOSE_FILE="$(cygpath -m "$COMPOSE_FILE")"; fi
down() { docker compose -f "$COMPOSE_FILE" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap down EXIT
down
docker compose -f "$COMPOSE_FILE" run --rm driver
echo "test-relay-workspace-apiserver: OK"
