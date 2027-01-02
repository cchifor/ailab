#!/usr/bin/env bash
# rules-lint.sh — `promtool check rules` over every kubernetes/apps/infrastructure/monitoring/*-rules.yaml.
#
# WHY: kustomize build + kubeconform (scripts/manifest-lint.sh, C-P0-05) prove a PrometheusRule is a
# well-formed CRD object; neither parses a single `expr`. A rule whose PromQL does not parse is
# rejected by prometheus-operator at reconcile time and the WHOLE file's rules silently vanish from
# Prometheus — the same "coverage that watches nothing" defect agentforge-rules.yaml's header is
# about. promtool is the only tool that type-checks the expressions, so it runs here on every PR.
#
# HOW: promtool reads a plain `groups:` document, not the CRD wrapper, so scripts/promrule-spec.py
# (stdlib only — the CI runner has no PyYAML) first cuts each manifest's `spec:` into a scratch
# directory, failing closed on anything it cannot extract exactly; then ONE docker run checks them
# all (the unit tests below run one container per fixture). The prometheus image is distroless (no shell):
# the file list is expanded HERE and passed as explicit /rules/<name> arguments, and `--entrypoint promtool`
# replaces the server binary.
#
# FAIL CLOSED, in the idiom of manifest-lint.sh / broker-inventory.yaml: `set -euo pipefail`, no
# `|| true`, no soft skips. No python, no docker, zero rules files, an extraction that fails, or a
# promtool error is a non-zero exit from THIS script. And the two tools must AGREE on how many
# rules they saw: promrule-spec.py reports the `- alert:`/`- record:` count it extracted, promtool
# prints "N rules found" per file, and a mismatch between the two totals is a failure — that is
# the guard against the one way this gate could pass while checking less than the whole file
# (a truncated extraction, which the extractor's own count check also refuses).
#
# IMAGE IS DIGEST-PINNED (Prometheus v3.5.0 LTS; the cluster runs kube-prometheus-stack 86.x, a v3
# Prometheus, so its promtool — stricter than v2 — is the one whose verdict matters). quay.io, not
# Docker Hub: anonymous Docker Hub pulls 429 on this estate (kube-prometheus-stack.yaml). Re-pin:
#   docker pull quay.io/prometheus/prometheus:vX.Y.Z && docker inspect --format '{{index .RepoDigests}}' ...
#
# UNIT TESTS TOO, not just `check rules`: a rule whose PromQL parses can still be one that
# can never fire. Both obvious thresholds for reviewbot-rules.yaml were wrong that way when
# first written (`oldest_job_age > 3600` could not fire during a 50-minute incident; an ungated
# 6h no-success rule fired for 369 minutes across a healthy 48h window). So any
# monitoring/*-rules.test.yaml is run through `promtool test rules`, which evaluates the real
# expressions against synthetic series and asserts which alerts fire. Optional by design — a
# rules file with no fixture is still checked, just not exercised.
#
# CI: .gitea/workflows/rules-lint.yaml runs this on every PR and every push to main (one job, fail closed) until
# manifest-lint.sh lands on main (C-P0-05, ailab#464); the intended hook there is one line,
# `bash scripts/rules-lint.sh`, after its kubeconform step, at which point that workflow folds
# into manifests.yaml.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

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

PROMETHEUS_IMAGE="quay.io/prometheus/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996"

# PULL with a bounded retry, before any check. A runner's dockerd sometimes loses a pull's containerd
# lease mid-extract ("failed to commit snapshot ...: NotFound: lease does not exist: not found"), and
# the implicit pull of `docker run` then failed this gate on a PR that changed no rule: ailab#1045
# (2026-10-03) and #1573 (2026-11-02, red for two days until a rerun). That is a transport flake, not
# a verdict, so only the PULL is retried; every check below still fails closed. An image already
# present (same digest) is used as is.
if ! docker image inspect "$PROMETHEUS_IMAGE" >/dev/null 2>&1; then
  pulled=0
  for attempt in 1 2 3; do
    if docker pull -q "$PROMETHEUS_IMAGE" >/dev/null; then
      pulled=1
      break
    fi
    echo "docker pull of the promtool image failed (attempt $attempt/3)" >&2
    if [ "$attempt" -lt 3 ]; then
      sleep $((attempt * 10))
    fi
  done
  if [ "$pulled" -ne 1 ]; then
    echo "could not pull $PROMETHEUS_IMAGE after 3 attempts; failing closed" >&2
    exit 1
  fi
fi
# DISCOVERY IS BY CONTENT, REPO-WIDE, not by a directory plus a filename glob.
# 2026-09-10, codex pre-merge review: the gate used to scan only
# kubernetes/apps/infrastructure/monitoring/*-rules.yaml, and a CRITICAL alert added at
# kubernetes/apps/apps/gatus/prometheusrule.yaml was excluded TWICE OVER -- wrong directory and
# wrong filename pattern -- so nothing ever ran promtool over it. A gate whose coverage depends on
# where someone chose to put a file, and what they chose to call it, is the "coverage that watches
# nothing" defect this repo keeps writing headers about, one level up. Every object that declares
# `kind: PrometheusRule` anywhere under kubernetes/ is now checked, so a new rule file cannot be
# silently outside the gate no matter where it lands. Both spellings of the extension, because
# kubernetes/ already carries `.yml` files and an extension is just another naming convention.
RULES_ROOT="kubernetes"
mapfile -t RULE_FILES < <(grep -rl --include='*.yaml' --include='*.yml' '^kind: PrometheusRule' "$RULES_ROOT" | sort)
if [ "${#RULE_FILES[@]}" -eq 0 ]; then
  echo "no PrometheusRule manifests found under $RULES_ROOT/ — failing closed (expected > 0)" >&2
  exit 1
fi
echo "found ${#RULE_FILES[@]} PrometheusRule manifests under $RULES_ROOT/ (discovered by kind:, not by path)"
printf '  %s\n' "${RULE_FILES[@]}"

# A scratch dir (not a repo path) so nothing has to be gitignored; removed on every exit path.
# mktemp -d is 0700 and the prometheus image runs promtool as `nobody`, which then cannot even
# stat the bind mount ("permission denied") — so the dir and the specs are made world-readable
# (they are copies of committed, non-secret rule files; nothing else is ever written there).
OUT_DIR="$(mktemp -d)"
trap 'rm -rf "$OUT_DIR"' EXIT
chmod 755 "$OUT_DIR"

"$PY" --version
# The extractor's stdout is kept (not just streamed) for the rule-count reconciliation below; the
# scratch files live OUTSIDE $OUT_DIR so nothing but the specs is ever bind-mounted into promtool.
LOG_DIR="$(mktemp -d)"
trap 'rm -rf "$OUT_DIR" "$LOG_DIR"' EXIT
"$PY" scripts/promrule-spec.py --out "$OUT_DIR" "${RULE_FILES[@]}" | tee "$LOG_DIR/extract.log"
chmod 644 "$OUT_DIR"/*.y*ml
EXPECTED_RULES="$(sed -n 's/^promrule-spec: \([0-9][0-9]*\) rules across .*$/\1/p' "$LOG_DIR/extract.log")"
if ! [[ "$EXPECTED_RULES" =~ ^[0-9]+$ ]] || [ "$EXPECTED_RULES" -eq 0 ]; then
  echo "promrule-spec did not report a positive total rule count (got '${EXPECTED_RULES}') — failing closed" >&2
  exit 1
fi

CONTAINER_FILES=()
for f in "$OUT_DIR"/*.y*ml; do
  CONTAINER_FILES+=("/rules/$(basename "$f")")
done
if [ "${#CONTAINER_FILES[@]}" -ne "${#RULE_FILES[@]}" ]; then
  echo "extracted ${#CONTAINER_FILES[@]} specs for ${#RULE_FILES[@]} manifests — refusing to check a partial set" >&2
  exit 1
fi

echo "== promtool check rules over ${#CONTAINER_FILES[@]} extracted specs =="
docker run --rm -v "$OUT_DIR:/rules:ro" --entrypoint promtool "$PROMETHEUS_IMAGE" \
  check rules "${CONTAINER_FILES[@]}" 2>&1 | tee "$LOG_DIR/promtool.log"

# Reconcile: the sum of promtool's per-file "N rules found" must equal what was extracted.
FOUND_RULES="$(sed -n 's/.*SUCCESS: \([0-9][0-9]*\) rules found.*$/\1/p' "$LOG_DIR/promtool.log" | awk '{ s += $1 } END { print s + 0 }')"
if [ "$FOUND_RULES" -ne "$EXPECTED_RULES" ]; then
  echo "promtool found ${FOUND_RULES} rules but promrule-spec extracted ${EXPECTED_RULES} — the gate did not check the whole set" >&2
  exit 1
fi

# `promtool test rules` resolves each fixture's `rule_files:` RELATIVE TO THE FIXTURE, so the
# tests are copied in beside the extracted specs they name.
# A fixture is the sibling <rule-file-basename>.test.yaml, so discovery follows the rules rather
# than a second glob that could drift away from them.
TEST_FILES=()
for rf in "${RULE_FILES[@]}"; do
  cand="${rf%.*}.test.yaml"
  [ -f "$cand" ] && TEST_FILES+=("$cand")
done
if [ "${#TEST_FILES[@]}" -gt 0 ]; then
  CONTAINER_TESTS=()
  for f in "${TEST_FILES[@]}"; do
    cp "$f" "$OUT_DIR/$(basename "$f")"
    chmod 644 "$OUT_DIR/$(basename "$f")"
    CONTAINER_TESTS+=("/rules/$(basename "$f")")
  done
  # FAIL CLOSED on a fixture that loads nothing. promtool only WARNS when a `rule_files:`
  # entry matches no file, so a fixture naming a rules file that was never extracted (a
  # typo, a renamed manifest) would evaluate zero rules and pass - a gate checking nothing,
  # which is the exact defect this repo has already shipped once. Every referenced basename
  # must exist among the extracted specs.
  for t in "${TEST_FILES[@]}"; do
    # scripts/promtest-refs.py FAILS CLOSED when it cannot parse a nonempty rule_files
    # list, so `rule_files:` at EOF, written inline, or absent is an error rather than an
    # empty happy path that checks zero references. Captured (not piped into `while`) so
    # the extractor's exit status is not swallowed by the loop. NO PIPE: piping through `tr`
    # would put that exit status behind `set -o pipefail` (which this script does set, but a
    # gate whose fail-closed behaviour depends on a setting 90 lines away is one edit from
    # silently passing). promtest-refs.py writes LF on every platform instead.
    if ! refs="$("$PY" scripts/promtest-refs.py "$t")"; then
      echo "$(basename "$t"): unusable rule_files list - refusing a fixture that may load no rules" >&2
      exit 1
    fi
    while read -r ref; do
      [ -n "$ref" ] || continue
      if [ ! -f "$OUT_DIR/$ref" ]; then
        echo "$(basename "$t") references rule file '$ref', which is not among the extracted specs" >&2
        exit 1
      fi
    done <<< "$refs"
  done

  # ONE PROMTOOL PER FIXTURE, SIDE BY SIDE (2027-01-01). One promtool over all of them took 381 s, one fixture after
  # another, 225 of them backup-rules.test.yaml alone (67 groups, eval_time up to 216h at a 1m interval). Now the
  # test phase is about as long as its longest fixture. The biggest fixture begins first, so that no long one is the
  # last to begin. promtool evaluates a fixture on one processor: as many places as the runner has, at most 8.
  # The verdict is the one of the single run: each fixture's output is printed whole (the failed ones last), and a
  # fixture that fails, or one that reports no verdict at all, makes this script exit non-zero. On a 6-processor
  # runner the 45 fixtures of 2027-01-01 took the node from 1.2 to at most 1.6 GiB in use.
  # Names go from here to the workers NUL-separated, so a name is passed as it is, whatever it holds.
  PLACES="$(nproc)"
  if [ "$PLACES" -gt 8 ]; then
    PLACES=8
  fi
  mapfile -d '' -t ORDERED < <(for f in "${CONTAINER_TESTS[@]}"; do
    printf '%s\t%s\0' "$(( $(wc -c < "$OUT_DIR/${f#/rules/}") ))" "${f#/rules/}"
  done | sort -z -t "$(printf '\t')" -k1,1nr -k2 | cut -z -f2-)
  UNIQUE="$(printf '%s\0' "${ORDERED[@]}" | sort -zu | tr -cd '\0' | wc -c)"
  if [ "${#ORDERED[@]}" -ne "${#CONTAINER_TESTS[@]}" ] || [ "$UNIQUE" -ne "${#CONTAINER_TESTS[@]}" ]; then
    echo "ordered ${#ORDERED[@]} fixtures (${UNIQUE} names) of ${#CONTAINER_TESTS[@]}: two with one name, or one lost — failing closed" >&2
    exit 1
  fi

  echo "== promtool test rules over ${#CONTAINER_TESTS[@]} fixture(s), ${PLACES} at a time =="
  # $1 the specs, $2 the image, $3 the logs (a mktemp -d of this run), $4 the fixture. Its output goes to
  # test.<fixture>, its verdict to ok.<fixture> or FAILED.<fixture>, and one line with its time to this log as soon
  # as it is done.
  # shellcheck disable=SC2016  # expanded by the bash that xargs starts for each fixture, not here
  ONE='start=$SECONDS
    if docker run --rm -v "$1:/rules:ro" --entrypoint promtool "$2" test rules "/rules/$4" >"$3/test.$4" 2>&1; then
      verdict=ok
    else
      verdict=FAILED
    fi
    echo "$verdict $4 $((SECONDS - start))s" | tee "$3/$verdict.$4"
    [ "$verdict" = ok ]'
  XARGS=0
  printf '%s\0' "${ORDERED[@]}" | xargs -0 -n 1 -P "$PLACES" bash -c "$ONE" rules-lint "$OUT_DIR" "$PROMETHEUS_IMAGE" "$LOG_DIR" || XARGS=$?
  FAILED_TESTS=()
  SILENT_TESTS=()
  for name in "${ORDERED[@]}"; do
    if [ -f "$LOG_DIR/ok.$name" ]; then
      cat "$LOG_DIR/test.$name"
    elif [ -f "$LOG_DIR/FAILED.$name" ]; then
      FAILED_TESTS+=("$name")
    else
      SILENT_TESTS+=("$name")
    fi
  done
  # What failed comes last, where a reader looks; a fixture with no verdict shows what its promtool wrote, if anything.
  for name in "${FAILED_TESTS[@]}" "${SILENT_TESTS[@]}"; do
    if [ -f "$LOG_DIR/FAILED.$name" ]; then
      printf '\n=== FAILED %s\n' "$name"
    else
      printf '\n=== NO VERDICT %s\n' "$name"
    fi
    cat "$LOG_DIR/test.$name" 2>/dev/null || echo "(it wrote nothing)"
  done
  if [ "${#SILENT_TESTS[@]}" -ne 0 ]; then
    echo "only $(( ${#ORDERED[@]} - ${#SILENT_TESTS[@]} )) of ${#ORDERED[@]} fixtures reported a verdict, none from: ${SILENT_TESTS[*]} — failing closed" >&2
    exit 1
  fi
  if [ "${#FAILED_TESTS[@]}" -ne 0 ]; then
    echo "promtool test rules failed: ${FAILED_TESTS[*]}" >&2
    exit 1
  fi
  if [ "$XARGS" -ne 0 ]; then
    echo "every fixture reported ok, but xargs ended with ${XARGS} — failing closed" >&2
    exit 1
  fi
  REPORTED="${#ORDERED[@]}"
  echo "promtool test rules: ${REPORTED} fixtures, every one SUCCESS"
else
  echo "no <rule>.test.yaml fixtures beside any discovered PrometheusRule — skipping promtool test rules"
fi

echo "rules-lint: OK (${#RULE_FILES[@]} PrometheusRule specs, ${FOUND_RULES} rules checked by promtool)"
