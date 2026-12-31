#!/usr/bin/env bash
# alertmanager-routes-lint.sh — `amtool check-config` and `amtool config routes test` over the Alertmanager
# config in kube-prometheus-stack.yaml, against the cases in
# kubernetes/apps/infrastructure/monitoring/alertmanager-routes.test.txt.
#
# WHY: the phone's delivery policy (2026-12-15: topic ailab-alerts for the criticals and named warnings,
# ailab-alerts-low for the rest, info dropped) lives in an ordered, first-match route tree with regex allowlists.
# kustomize and kubeconform see a HelmRelease's values as opaque data. An edit can demote a critical alert to
# the low topic, or send a noisy warning to the phone, and still pass every other gate. So the cases run on
# every PR, and each one names the receiver its label set must reach.
#
# HOW: scripts/alertmanager-config.py (stdlib: the CI runner has no PyYAML) cuts spec.values.alertmanager.config
# into a plain alertmanager.yaml, failing closed on anything it cannot cut exactly; its self-test
# (scripts/tests/test-alertmanager-config.py) runs first and proves those refusals. ONE docker run of the
# Alertmanager image that the cluster runs (v0.33.0, digest-pinned, quay.io not Docker Hub, see rules-lint.sh)
# checks the config and runs every case. password_file points at a Secret mount that does not exist here:
# a placeholder file (not a credential) is bind-mounted at that path, because amtool loads the config the way
# Alertmanager does.
#
# RECEIVERS TOO: a route case only names a receiver, so swapping two receivers' topic URLs would pass every
# case. The `@receiver` lines of the cases file pin each receiver's URL, username and password_file, and must
# equal the cutter's receiver summary exactly (no receiver missing, none extra).
#
# FAIL CLOSED, as rules-lint.sh: `set -euo pipefail`, no soft skips. A missing python or docker, an extraction
# it cannot do, a config amtool rejects, zero cases, a malformed case line (an empty value, a label given
# twice), a receiver that differs from its `@receiver` line, an amtool run that exits non-zero, or any case
# reaching another receiver is a non-zero exit. The number of cases amtool reports as passed must equal the
# number in the file. Re-pin the image:
#   docker pull quay.io/prometheus/alertmanager:vX.Y.Z && docker inspect --format '{{index .RepoDigests}}' ...
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

HELMRELEASE="kubernetes/apps/infrastructure/monitoring/kube-prometheus-stack.yaml"
CASES="kubernetes/apps/infrastructure/monitoring/alertmanager-routes.test.txt"
ALERTMANAGER_IMAGE="quay.io/prometheus/alertmanager:v0.33.0@sha256:af26fbe4dd1886ac0efd7bd55cd9027da262e105b137a376522b7c14c3626e4a"
PASSWORD_FILE="/etc/alertmanager/secrets/ntfy-auth/password"

if command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "no python3/python on the runner — failing closed rather than skipping the gate" >&2
  exit 1
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "no docker on the runner — failing closed rather than skipping the gate" >&2
  exit 1
fi

# The cutter's own refusals first (stdlib, no docker): the forms it cannot read exactly must stay refused.
"$PY" scripts/tests/test-alertmanager-config.py

# The pull alone is retried, as in rules-lint.sh (a lost containerd lease is a transport flake, not a verdict).
if ! docker image inspect "$ALERTMANAGER_IMAGE" >/dev/null 2>&1; then
  pulled=0
  for attempt in 1 2 3; do
    if docker pull -q "$ALERTMANAGER_IMAGE" >/dev/null; then
      pulled=1
      break
    fi
    echo "docker pull of the amtool image failed (attempt $attempt/3)" >&2
    if [ "$attempt" -lt 3 ]; then
      sleep $((attempt * 10))
    fi
  done
  if [ "$pulled" -ne 1 ]; then
    echo "could not pull $ALERTMANAGER_IMAGE after 3 attempts; failing closed" >&2
    exit 1
  fi
fi

# World-readable scratch: the image runs amtool as `nobody` (the same reason as rules-lint.sh). The log lives
# outside it, so only the config, the cases and the placeholder are mounted.
OUT_DIR="$(mktemp -d)"
LOG_DIR="$(mktemp -d)"
trap 'rm -rf "$OUT_DIR" "$LOG_DIR"' EXIT
chmod 755 "$OUT_DIR"
"$PY" scripts/alertmanager-config.py "$HELMRELEASE" "$OUT_DIR/alertmanager.yaml" "$LOG_DIR/receivers.actual"
printf 'placeholder-not-a-credential\n' > "$OUT_DIR/password"

# Cases: `<receiver>[,<receiver>...] <label=value>...`, and `@receiver <name> <url> <username> <password_file>` (`-` for none);
# comments (from a `#` at the start or after whitespace) and blank lines skipped. Each is checked for shape
# here, so a typo is an error rather than a case amtool quietly reads some other way.
: > "$OUT_DIR/cases"
: > "$LOG_DIR/receivers.expected"
n=0
while IFS= read -r raw || [ -n "$raw" ]; do
  # A comment starts at a `#` that opens the line or follows whitespace, so a `#` inside a URL stays.
  line="$(printf '%s' "$raw" | sed -E 's/(^|[[:space:]])#.*$//' | tr -s ' \t' '  ' | sed 's/^ //; s/ $//')"
  [ -n "$line" ] || continue
  if [[ "$line" == @receiver\ * ]]; then
    if ! [[ "$line" =~ ^@receiver\ [A-Za-z0-9_-]+\ [^\ ]+\ [^\ ]+\ [^\ ]+$ ]]; then
      echo "malformed receiver line in $CASES: '$raw'" >&2
      exit 1
    fi
    printf '%s\n' "${line#@receiver }" >> "$LOG_DIR/receivers.expected"
    continue
  fi
  if ! [[ "$line" =~ ^[A-Za-z0-9_-]+(,[A-Za-z0-9_-]+)*(\ [A-Za-z_][A-Za-z0-9_]*=[^\ =]+)+$ ]]; then
    echo "malformed case in $CASES: '$raw'" >&2
    exit 1
  fi
  dup="$(printf '%s\n' "$line" | tr ' ' '\n' | tail -n +2 | cut -d= -f1 | sort | uniq -d)"
  if [ -n "$dup" ]; then
    echo "a label is given twice ($dup) in $CASES: '$raw'" >&2
    exit 1
  fi
  printf '%s\n' "$line" >> "$OUT_DIR/cases"
  n=$((n + 1))
done < "$CASES"
if [ "$n" -eq 0 ]; then
  echo "no cases in $CASES — failing closed" >&2
  exit 1
fi
if ! [ -s "$LOG_DIR/receivers.expected" ]; then
  echo "no @receiver lines in $CASES — failing closed" >&2
  exit 1
fi
if ! diff <(sort "$LOG_DIR/receivers.expected") <(sort "$LOG_DIR/receivers.actual"); then
  echo "the receivers differ from the @receiver lines in $CASES (< expected, > the config)" >&2
  exit 1
fi
# The placeholder is mounted at one path: every receiver that reads a password file must read that one.
if awk -v p="$PASSWORD_FILE" '$4 != "-" && $4 != p { bad = 1 } END { exit !bad }' "$LOG_DIR/receivers.actual"; then
  echo "a receiver reads a password_file other than $PASSWORD_FILE: update PASSWORD_FILE here" >&2
  exit 1
fi
echo "receivers: $(wc -l < "$LOG_DIR/receivers.actual") as pinned"
chmod 644 "$OUT_DIR"/*

echo "== amtool check-config + $n routing cases =="
# The loop runs inside the image (busybox sh): one container for every case. It prints one line per case and
# a final `passed=N failed=M`, which is reconciled below.
if ! docker run --rm -v "$OUT_DIR:/am:ro" -v "$OUT_DIR/password:$PASSWORD_FILE:ro" --entrypoint sh "$ALERTMANAGER_IMAGE" -c '
  set -u
  amtool check-config /am/alertmanager.yaml || exit 1
  passed=0; failed=0
  while read -r expect labels; do
    # Both must hold: amtool exits 0, and it printed exactly the expected receiver (or receivers, joined by commas).
    if got=$(amtool config routes test --config.file=/am/alertmanager.yaml $labels 2>&1) && [ "$got" = "$expect" ]; then
      passed=$((passed + 1)); echo "ok    $expect <- $labels"
    else
      failed=$((failed + 1)); echo "FAIL  expected $expect, got $got (exit status checked too) <- $labels"
    fi
  done < /am/cases
  echo "passed=$passed failed=$failed"
  [ "$failed" -eq 0 ]
' | tee "$LOG_DIR/amtool.log"; then
  echo "alertmanager-routes-lint: FAILED (amtool rejected the config, or a case reached another receiver)" >&2
  exit 1
fi

summary="$(tail -n 1 "$LOG_DIR/amtool.log")"
if [ "$summary" != "passed=$n failed=0" ]; then
  echo "amtool reported '$summary' for $n cases — the gate did not run every case" >&2
  exit 1
fi
echo "alertmanager-routes-lint: OK ($n cases)"
