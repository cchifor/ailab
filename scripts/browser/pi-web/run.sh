#!/usr/bin/env bash
# Run the live pi-web browser suite in docker compose. Usage:
#   PI_WEB_RUN_LIVE_UI_TEST=1 [PI_WEB_ALLOW_RESTART=1] [PI_WEB_ONLY='3|4'] ./run.sh
set -euo pipefail
cd "$(dirname "$0")"
[ "${PI_WEB_RUN_LIVE_UI_TEST:-}" = 1 ] || { echo "Set PI_WEB_RUN_LIVE_UI_TEST=1 (the suite sends real prompts to the live pi-web)" >&2; exit 2; }
# _out/ is gitignored, so a git worktree has none: take the main checkout's kubeconfig.
if [ -z "${PI_WEB_KUBECONFIG:-}" ]; then
  main="$(cd "$(git rev-parse --git-common-dir)/.." && pwd -P)"
  export PI_WEB_KUBECONFIG="$main/kubernetes/infra/_out/kubeconfig"
fi
[ -f "$PI_WEB_KUBECONFIG" ] || { echo "kubeconfig not found: $PI_WEB_KUBECONFIG" >&2; exit 2; }
export MSYS_NO_PATHCONV=1
trap 'docker compose down -t 2 --remove-orphans >/dev/null 2>&1 || true' EXIT
# `run`, not `up --abort-on-container-exit`: the port-forward service ends when the pod restarts (test 9) and compose
# would stop everything with it. `run` keeps the tests going and returns their exit code.
docker compose build tests
docker compose run --rm tests
