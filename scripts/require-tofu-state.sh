#!/usr/bin/env bash
# require-tofu-state.sh <module-dir>: exit 1, before any tofu runs, when <module-dir>/terraform.tfstate is
# absent, empty, or holds no resources. The justfile's dev-workers-plan/-apply call it first.
#
# WHY: on 2026-12-27 the dev-workers and runners states (and cloudlab's ci-runners state) were moved, not
# copied, to dev-worker-4, and the workstation copies renamed. A plan in a checkout without the state starts
# from nothing, and an apply would try to create every VM of the module again (it fails only on the taken
# vmids, after it has started). See docs/runbooks/dev-workers.md, section "State and known plan lines".
#
# Tests: scripts/tests/test_require_tofu_state.py.
set -euo pipefail

dir="${1:?usage: require-tofu-state.sh <module-dir>}"
state="$dir/terraform.tfstate"

why=""
if [ ! -e "$state" ]; then
  why="is absent"
elif [ ! -s "$state" ]; then
  why="is empty"
elif grep -Eq '"resources"[[:space:]]*:[[:space:]]*\[[[:space:]]*\]' "$state"; then
  why="holds no resources"
fi

if [ -n "$why" ]; then
  cat >&2 <<EOF
require-tofu-state: refusing to run tofu in $dir: $state $why.
A plan here would start from no state, and an apply would try to create every VM of the module again.
Since 2026-12-27 the dev-workers and runners states (and cloudlab's ci-runners state) live on dev-worker-4,
in ~/vm-apply-20261227/{ailab,cloudlab}/kubernetes/infra/<module>/terraform.tfstate, with a copy on
operator-1 in ~/tofu-state-20261227/. Run tofu where the state is, or put the state back here first.
See docs/runbooks/dev-workers.md, section "State and known plan lines".
EOF
  exit 1
fi
