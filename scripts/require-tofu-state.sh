#!/usr/bin/env bash
# require-tofu-state.sh <module-dir>: exit 1, before any tofu runs, unless <module-dir>/terraform.tfstate is a
# readable JSON state whose top-level `resources` is a non-empty array, and the directory carries no mark of a
# state that was moved away. The justfile's dev-workers-plan/-apply call it first. It fails closed: anything it
# cannot confirm, including the lack of a JSON parser, is a refusal.
#
# WHY: on 2026-12-27 the dev-workers and runners states (and cloudlab's ci-runners state) were moved, not
# copied, to dev-worker-4. The workstation copies were renamed `terraform.tfstate.moved-to-dev-worker-4-20261227`,
# next to a `STATE-MOVED-TO-DEV-WORKER-4.txt` note. A plan in a checkout without the state starts from nothing,
# and an apply would try to create every VM of the module again (it fails only on the taken vmids, after it has
# started). The renamed copy predates that day's applies: renamed or copied back, it would plan operator-1,
# dev-worker-7 and dev-worker-8 (dev-operator, dev-worker-5 and dev-worker-6 since 2026-12-28) as creates. So a `terraform.tfstate.moved-to-*` file or a `STATE-MOVED-TO-*` note
# in the directory is a refusal. The note survives a rename back. See docs/runbooks/dev-workers.md, "State and
# known plan lines".
#
# The JSON check uses jq, else python3, else python, whichever runs first.
#
# Tests: scripts/tests/test_require_tofu_state.py.
set -uo pipefail

dir="${1:?usage: require-tofu-state.sh <module-dir>}"
state="$dir/terraform.tfstate"

# 0 = a JSON object whose top-level resources is a non-empty array; 1 = not; 3 = no parser ran.
check_json() {
  if command -v jq >/dev/null 2>&1; then
    jq -e 'type == "object" and (.resources | type == "array" and length > 0)' "$1" >/dev/null 2>&1 && return 0
    return 1
  fi
  local py
  for py in python3 python; do
    if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import json' >/dev/null 2>&1; then
      "$py" -c 'import json, sys
s = json.load(open(sys.argv[1], encoding="utf-8"))
sys.exit(0 if isinstance(s, dict) and isinstance(s.get("resources"), list) and s["resources"] else 1)' "$1" \
        >/dev/null 2>&1 && return 0
      return 1
    fi
  done
  return 3
}

why=""
mark=""
for f in "$dir"/terraform.tfstate.moved-to-* "$dir"/STATE-MOVED-TO-*; do
  [ -e "$f" ] && mark="$f" && break
done
if [ -n "$mark" ]; then
  why="sits next to $(basename "$mark"), the mark of a state moved away from this checkout"
elif [ ! -e "$state" ]; then
  why="is absent"
elif [ ! -f "$state" ]; then
  why="is not a regular file"
elif [ ! -r "$state" ]; then
  why="is not readable"
elif [ ! -s "$state" ]; then
  why="is empty"
else
  check_json "$state"
  case $? in
    0) ;;
    3) why="could not be checked: no JSON parser (jq, python3 or python) runs here" ;;
    *) why="is not valid JSON with a non-empty top-level resources list" ;;
  esac
fi

if [ -n "$why" ]; then
  cat >&2 <<EOF
require-tofu-state: refusing to run tofu in $dir: $state $why.
A plan here could start from no state or an old one, and an apply would try to create VMs that exist.
Since 2026-12-27 the dev-workers and runners states (and cloudlab's ci-runners state) live on dev-worker-4,
in ~/vm-apply-20261227/{ailab,cloudlab}/kubernetes/infra/<module>/terraform.tfstate. That copy is the one to
plan and apply from; dev-operator's ~/tofu-state-20261227/ is a backup of it. Run tofu where the state is. To
bring it here instead, copy the CURRENT state from dev-worker-4, compare its serial and sha256 with the
source, and only then move the terraform.tfstate.moved-to-* file and the STATE-MOVED-TO-* note out of this
directory. Never rename or copy a moved-to file back: it predates the 2026-12-27 applies.
See docs/runbooks/dev-workers.md, section "State and known plan lines".
EOF
  exit 1
fi
