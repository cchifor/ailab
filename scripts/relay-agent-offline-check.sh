#!/usr/bin/env bash
# The ONE offline entry point of the Relay agent VM automation (relay VM provider, relay#1051;
# docs/runbooks/relay-agent-automation.md, "The offline check").
#
#   bash scripts/relay-agent-offline-check.sh        (or: just relay-agent-offline-check)
#   bash scripts/relay-agent-offline-check.sh --beside-script-tests
#
# The second form is for .gitea/workflows/relay-agent-offline-check.yaml and nobody else. On the same commit
# .gitea/workflows/script-tests.yaml runs every module of scripts/tests. So the long ones named in `there` below are
# left out here, each with a line in the log. Everything else runs here too: a new test, one that needs tofu, which
# that workflow does not have, every shell test, and the tests that hold script-tests to what this relies on.
#
# It READS FILES. It makes no call to Proxmox, OpenBao, the forge, the cluster or a host, needs no credential,
# and changes nothing outside the temporary directories its tests make. It never makes a plan and never
# converges a host: a plan is the in-cluster controller's, a host converge is the host's own pull timer.
#
# Steps, all run even after a failure, so one run shows every problem:
#   1. every validator's `check`: scripts/edge/agent_pins.py, and every scripts/relay_agent_*.py and
#      scripts/relay-agent-*.py whose source registers a subcommand named "check" (the quoted word; the file is
#      read, not run, to find that out). The four REQUIRED ones below must exist and must have it; a script
#      with no `check` is named in the output and not run. A script that names "check" for another reason
#      fails here, loudly, which is the safe side;
#   2. every relay-agent unit test, one module per run: scripts/tests/test_relay_agent_*.py, and
#      test_gitea_runner_kvm.py, which pins docs/runbooks/relay-agent-vm-kvm-runner.md;
#   3. `bash -n` on every relay-agent shell file, and then every scripts/tests/test-relay-agent-*.sh
#      (behaviour tests against stand-ins; each one refuses unless its stand-ins are first on PATH);
#   4. every relay-agent YAML file parses;
#   5. `tofu fmt -check -diff` on every relay-agent module, WHEN tofu is installed.
#
# Exit 0: every step passed. Exit 1: at least one failed; each is printed as `FAIL <step>` and listed again at
# the end. Exit 2: the check could not start (no python, not a checkout, an argument that it does not know).
#
# FAIL CLOSED: no step is skipped silently. Without tofu, step 5 prints `SKIP` and the summary counts it; set
# RELAY_AGENT_OFFLINE_CHECK_REQUIRE_TOFU=1 (CI does) to make a missing tofu a failure.
# RELAY_AGENT_OFFLINE_CHECK_TOFU names the binary (default `tofu`).
#
# Second line of defence, should a step ever reach for the network or a credential anyway: every credential
# variable this estate uses is dropped from the environment, the kubeconfig path names nothing, and every
# proxy variable points at a closed port (loopback stays direct: the tests run their fakes there).
set -uo pipefail

beside=""
case "$#:${1:-}" in
  0:) ;;
  1:--beside-script-tests) beside=1 ;;
  *)
    echo "usage: relay-agent-offline-check.sh [--beside-script-tests]" >&2
    exit 2
    ;;
esac

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/.." && pwd)"
cd "$root" || exit 2
if [[ ! -d scripts/tests ]]; then
  echo "relay-agent-offline-check: $root is not a checkout (no scripts/tests)" >&2
  exit 2
fi

for name in $(compgen -e); do
  case "$name" in
    BAO_* | VAULT_* | PROXMOX_VE_* | PM_VE_* | PVE_* | TF_VAR_* | TF_ENCRYPTION | GITEA_TOKEN | FORGE_TOKEN)
      unset "$name"
      ;;
  esac
done
export KUBECONFIG="/nonexistent/relay-agent-offline-check/kubeconfig"
export HTTPS_PROXY="http://127.0.0.1:9" HTTP_PROXY="http://127.0.0.1:9" ALL_PROXY="http://127.0.0.1:9"
export https_proxy="$HTTPS_PROXY" http_proxy="$HTTP_PROXY" all_proxy="$ALL_PROXY"
export NO_PROXY="localhost,127.0.0.1,::1" no_proxy="localhost,127.0.0.1,::1"
export PYTHONDONTWRITEBYTECODE=1

if command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "relay-agent-offline-check: no python3 and no python: failing closed, nothing was checked" >&2
  exit 2
fi
TOFU="${RELAY_AGENT_OFFLINE_CHECK_TOFU:-tofu}"

failures=()
passed=0
skipped=0
left_out=0

fail() {
  printf 'FAIL %s\n' "$1"
  failures+=("$1")
}

# step LABEL COMMAND...   runs the command; a non-zero exit is a failure of that step, and the run goes on.
step() {
  local label="$1" status
  shift
  printf -- '---- %s\n' "$label"
  "$@"
  status=$?
  if [[ "$status" -eq 0 ]]; then
    printf 'ok   %s\n' "$label"
    passed=$((passed + 1))
  else
    fail "$label (exit $status)"
  fi
}

# The unit tests that script-tests runs on the same commit and that take most of the time here: 19 of 24 minutes on a
# runner (1 January 2027). None of them has the word tofu (test_relay_agent_automation_index.py), and
# test_relay_agent_ci_workflows.py is never one of them: it holds that script-tests runs for all that starts this check.
there=(
  test_relay_agent_guest_units
  test_relay_agent_host_run
  test_relay_agent_iac_provision
  test_relay_agent_owner_bootstrap
  test_relay_agent_plan_review
  test_relay_agent_sdn_guard
  test_relay_agent_site
  test_relay_agent_vm_job
)

shopt -s nullglob

# 1. The validators.
required_validators=(
  scripts/edge/agent_pins.py
  scripts/relay_agent_sdn.py
  scripts/relay_agent_outer_filter.py
  scripts/relay_agent_firewall.py
)
validators=("${required_validators[@]}")
for path in scripts/relay_agent_*.py scripts/relay-agent-*.py; do
  known=0
  for have in "${validators[@]}"; do
    [[ "$have" == "$path" ]] && known=1
  done
  [[ "$known" -eq 0 ]] && validators+=("$path")
done

is_required() {
  local have
  for have in "${required_validators[@]}"; do
    [[ "$have" == "$1" ]] && return 0
  done
  return 1
}

no_check=()
for path in "${validators[@]}"; do
  if [[ ! -f "$path" ]]; then
    fail "validator $path is missing"
    continue
  fi
  if grep -Eq "[\"']check[\"']" "$path"; then
    step "validator $path check" "$PY" "$path" check
  elif is_required "$path"; then
    fail "validator $path has no \`check\` subcommand"
  else
    no_check+=("$path")
  fi
done
for path in "${no_check[@]}"; do
  printf 'note no `check` subcommand: %s (its unit test is what checks it)\n' "$path"
done

# 2. The unit tests.
tests=(scripts/tests/test_relay_agent_*.py)
if [[ "${#tests[@]}" -eq 0 ]]; then
  fail "no relay-agent unit test was found under scripts/tests"
fi
[[ -f scripts/tests/test_gitea_runner_kvm.py ]] && tests+=(scripts/tests/test_gitea_runner_kvm.py)
# That script-tests runs every module, and is red with one that fails. It must not hang on script-tests alone.
[[ -n "$beside" ]] && tests+=(scripts/tests/test_script_tests_workflow.py)
for path in "${tests[@]}"; do
  module="scripts.tests.$(basename "$path" .py)"
  if [[ -n "$beside" && " ${there[*]} " == *" ${module##*.} "* ]]; then
    printf 'note left out: unit test %s (it runs in script-tests)\n' "$module"
    left_out=$((left_out + 1))
  else
    step "unit test $module" "$PY" -m unittest "$module"
  fi
done

# 3. The shell files.
shell_files=(
  scripts/relay-agent-*.sh
  scripts/tests/test-relay-agent-*.sh
  ansible/roles/relay_agent_*/files/*.sh
  ansible/roles/relay_agent_*/tests/*.sh
  ansible/roles/relay_agent_*/tests/*/*.sh
)
for path in "${shell_files[@]}"; do
  step "bash -n $path" bash -n "$path"
done
for path in scripts/tests/test-relay-agent-*.sh; do
  step "shell test $path" bash "$path"
done

# 4. The YAML files. Templates (*.j2) are not YAML until rendered and are left to their roles' tests.
yaml_files=(
  .gitea/workflows/relay-agent-*.yaml
  ansible/relay-agent-*.yml
  kubernetes/apps/clusters/ai/relay-agent-*.yaml
  kubernetes/apps/infrastructure/monitoring/relay-agent-*.yaml
  kubernetes/apps/relay-agent-*/*.yaml
  kubernetes/apps/relay-agent-*/*/*.yaml
  kubernetes/apps/relay-agent-*/*/*/*.yaml
  kubernetes/apps/tofu-controller/*.yaml
  kubernetes/infra/relay-agent-*/*.yaml
)
if [[ "${#yaml_files[@]}" -gt 0 ]]; then
  yaml_program='
import sys
import yaml

bad = 0
for path in sys.argv[1:]:
    try:
        with open(path, encoding="utf-8") as handle:
            list(yaml.safe_load_all(handle))
    except Exception as error:  # a parse error of any kind is a failure of this file
        bad += 1
        print(f"{path}: {error}")
print(f"{len(sys.argv) - 1} file(s) read, {bad} failed")
sys.exit(1 if bad else 0)
'
  step "YAML parses (${#yaml_files[@]} relay-agent files)" "$PY" -c "$yaml_program" "${yaml_files[@]}"
fi

# 5. The module format.
tofu_dirs=()
for dir in kubernetes/infra/relay-agent-*/; do
  dir="${dir%/}"
  module_files=("$dir"/*.tf)
  [[ "${#module_files[@]}" -gt 0 ]] && tofu_dirs+=("$dir")
done
tofu_files=(tofu/relay-agent-*.tf)
if command -v "$TOFU" >/dev/null 2>&1; then
  for dir in "${tofu_dirs[@]}"; do
    step "tofu fmt $dir" "$TOFU" -chdir="$dir" fmt -check -diff
  done
  for path in "${tofu_files[@]}"; do
    step "tofu fmt $path" "$TOFU" fmt -check -diff "$path"
  done
elif [[ "${RELAY_AGENT_OFFLINE_CHECK_REQUIRE_TOFU:-0}" == "1" ]]; then
  fail "tofu fmt: \`$TOFU\` is not installed and RELAY_AGENT_OFFLINE_CHECK_REQUIRE_TOFU=1"
else
  printf 'SKIP tofu fmt: `%s` is not installed; %s module(s) and %s file(s) were NOT format-checked\n' \
    "$TOFU" "${#tofu_dirs[@]}" "${#tofu_files[@]}"
  skipped=$((skipped + 1))
fi

printf -- '----\n'
if [[ -n "$beside" ]]; then
  printf '%s left out: script-tests runs them on the same commit\n' "$left_out"
fi
printf '%s passed, %s failed, %s skipped\n' "$passed" "${#failures[@]}" "$skipped"
if [[ "${#failures[@]}" -gt 0 ]]; then
  for label in "${failures[@]}"; do
    printf 'FAILED: %s\n' "$label"
  done
  echo "relay-agent-offline-check: FAILED"
  exit 1
fi
echo "relay-agent-offline-check: all steps passed"
