#!/usr/bin/env bash
# require-tofu-state.sh <module-dir>: exit 1, before any tofu runs, unless <module-dir>/terraform.tfstate is a
# readable state that tofu wrote with at least one resource, and no renamed-away copy sits beside it. The
# justfile's dev-workers-plan/-apply call it first. It fails closed: anything it cannot confirm is a refusal.
#
# WHY: on 2026-12-27 the dev-workers and runners states (and cloudlab's ci-runners state) were moved, not
# copied, to dev-worker-4, and the workstation copies renamed `terraform.tfstate.moved-to-dev-worker-4-20261227`.
# A plan in a checkout without the state starts from nothing, and an apply would try to create every VM of the
# module again (it fails only on the taken vmids, after it has started). The renamed copy predates that day's
# applies, so renaming it back would plan operator-1, dev-worker-7 and dev-worker-8 as creates: a sibling
# `terraform.tfstate.moved-to-*` is a refusal too. See docs/runbooks/dev-workers.md, "State and known plan lines".
#
# "Has resources" is a positive match on the shape tofu writes (two-space indent, `"resources": [` ending its
# line, the objects below). An empty `"resources": []`, a minified or hand-made file, a directory, an unreadable
# file or a grep error all refuse.
#
# Tests: scripts/tests/test_require_tofu_state.py.
set -uo pipefail

dir="${1:?usage: require-tofu-state.sh <module-dir>}"
state="$dir/terraform.tfstate"

why=""
moved=""
for f in "$dir"/terraform.tfstate.moved-to-*; do
  [ -e "$f" ] && moved="$f" && break
done
if [ -n "$moved" ]; then
  why="has a renamed-away copy beside it ($(basename "$moved")), so this checkout's state was moved elsewhere"
elif [ ! -e "$state" ]; then
  why="is absent"
elif [ ! -f "$state" ]; then
  why="is not a regular file"
elif [ ! -r "$state" ]; then
  why="is not readable"
elif [ ! -s "$state" ]; then
  why="is empty"
else
  grep -Eq '^  "resources": \[[[:space:]]*$' "$state"
  case $? in
    0) ;;
    1) why="holds no resources (or is not a state file tofu wrote)" ;;
    *) why="could not be read" ;;
  esac
fi

if [ -n "$why" ]; then
  cat >&2 <<EOF
require-tofu-state: refusing to run tofu in $dir: $state $why.
A plan here could start from no state or an old one, and an apply would try to create VMs that exist.
Since 2026-12-27 the dev-workers and runners states (and cloudlab's ci-runners state) live on dev-worker-4,
in ~/vm-apply-20261227/{ailab,cloudlab}/kubernetes/infra/<module>/terraform.tfstate. That copy is the one to
plan and apply from; operator-1's ~/tofu-state-20261227/ is a backup of it. Run tofu where the state is. To
bring it here instead, copy the CURRENT state from dev-worker-4 and compare its serial and sha256 with the
source. Never rename a terraform.tfstate.moved-to-* file back: it predates the 2026-12-27 applies.
See docs/runbooks/dev-workers.md, section "State and known plan lines".
EOF
  exit 1
fi
