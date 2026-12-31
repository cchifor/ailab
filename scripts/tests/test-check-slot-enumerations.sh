#!/bin/bash
# Fixtures for scripts/check-slot-enumerations.py — the gate that keeps the repo's dev-worker SLOT
# enumerations in step (ADR 0028). A consistency checker that cannot fail is worse than none: it
# reports OK while a retirement quietly misses a file. So this proves the FAILURE paths, not the
# happy one:
#   A. the repo as it stands passes;
#   B. a MISMATCHED enumeration fails (one slot removed from each source in turn);
#   C. a REFORMATTED/REMOVED source fails rather than dropping out of the comparison (a deleted
#      RoleBinding, a deleted env entry, a reflowed `for _n in (...)` line);
#   D. a slot that is both live and retired fails;
#   E. a project-scoped grant naming a slot that is not live fails (and a comment naming one does not);
#   F. and the inverse: a COMPLETE retirement (every live list, both RETIRED_SLOTS lists, the
#      per-project subjects) goes green — the stale scan must never make a correct retirement red.
# The checker is run against a COPY of the tree, so nothing here can touch the working repo.
# No docker, no cluster, no network. Exit non-zero on the first broken expectation.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CHECK=scripts/check-slot-enumerations.py
PY=python3; command -v python3 >/dev/null 2>&1 || PY=python

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# The files the checker reads, plus the script itself.
FILES=(
  "$CHECK"
  kubernetes/apps/infrastructure/security/openbao/k8stoken-sync.yaml
  kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml
  kubernetes/apps/infrastructure/platform-access/rbac.yaml
  kubernetes/apps/infrastructure/platform-access/pg-sync.yaml
  kubernetes/apps/trueswarm-e2e-tokens/token-sync.yaml
  kubernetes/apps/infrastructure/helmtest/namespaces.yaml
  kubernetes/infra/dev-workers/variables.tf
  inventory/hosts.yml
  ansible/group_vars/dev_workers.yml
  kubernetes/apps/clusters/ai/trueswarm-observer.yaml
  kubernetes/apps/clusters/ai/trueswarm-admin-observer.yaml
)
for f in "${FILES[@]}"; do
  mkdir -p "$WORK/$(dirname "$f")"
  cp "$REPO_ROOT/$f" "$WORK/$f"
done

run_check() { (cd "$WORK" && "$PY" "$CHECK" >"$WORK/.out" 2>&1); }   # status = the checker's
restore() { cp "$REPO_ROOT/$1" "$WORK/$1"; }
fail() { echo "FAIL: $*" >&2; [ -s "$WORK/.out" ] && sed 's/^/  | /' "$WORK/.out" >&2; exit 1; }
# edit <file> <python expression over `s`>  — rewrite a copied file
edit() {
  "$PY" - "$WORK/$1" "$2" <<'PY'
import io, sys
path, expr = sys.argv[1], sys.argv[2]
s = io.open(path, encoding="utf-8", newline="").read()
io.open(path, "w", encoding="utf-8", newline="").write(eval(expr))
PY
}
expect_fail() { # expect_fail <label> <substring the output must contain>
  if run_check; then fail "$1: the checker PASSED but should have failed"; fi
  grep -qF -- "$2" "$WORK/.out" || fail "$1: failed for the wrong reason (no '$2' in the output)"
  echo "  ok  $1"
}

echo "[A] the repo as it stands"
run_check || fail "the unmodified tree must pass"
grep -q "check-slot-enumerations: OK" "$WORK/.out" || fail "missing the OK line"
echo "  ok  unmodified tree passes"

echo "[B] a mismatched enumeration fails"
edit kubernetes/apps/infrastructure/platform-access/rbac.yaml \
  's.replace("  - { kind: ServiceAccount, name: platform-dw4, namespace: platform-access }\n", "", 1)'
expect_fail "a RoleBinding missing one subject" "DIFF"
restore kubernetes/apps/infrastructure/platform-access/rbac.yaml

edit inventory/hosts.yml 's.replace("        dev-worker-4:\n", "", 1)'
expect_fail "an inventory host removed" "DIFF"
restore inventory/hosts.yml

edit kubernetes/infra/dev-workers/variables.tf \
  's.replace(chr(34) + "dev-worker-4" + chr(34) + " = {", chr(34) + "dev-worker-9" + chr(34) + " = {", 1)'
expect_fail "a tofu map key renumbered" "DIFF"
restore kubernetes/infra/dev-workers/variables.tf

edit ansible/group_vars/dev_workers.yml 's.replace("  - dev-worker-4-bot\n", "", 1)'
expect_fail "a slot's Gitea login removed" "DIFF"
restore ansible/group_vars/dev_workers.yml

# Below a comment inside the block, so a parser that stopped at the first odd line would miss it.
edit ansible/group_vars/dev_workers.yml \
  's.replace("  - dev-worker-4-bot\n", "  - dev-worker-4-bot\n  # a later addition\n  - dev-worker-9-bot\n", 1)'
expect_fail "a Gitea login for a slot that is not live" "DIFF"
restore ansible/group_vars/dev_workers.yml

echo "[C] a removed or reformatted source fails instead of dropping out"
edit kubernetes/apps/infrastructure/platform-access/rbac.yaml \
  's[:s.index("kind: RoleBinding\nmetadata:\n  name: dev-worker-platform-observer\n  namespace: platform-edge") - 4]'
expect_fail "a whole RoleBinding deleted" "no dev-worker-platform-observer RoleBinding for namespace platform-edge"
restore kubernetes/apps/infrastructure/platform-access/rbac.yaml

edit kubernetes/apps/infrastructure/platform-access/pg-sync.yaml \
  's.replace(chr(34) + "1 2 3 4 5 6" + chr(34), chr(34) + "1 2 3 5 6" + chr(34), 1)'
expect_fail "the CronJob and bootstrap Job disagreeing on LIVE_SLOTS" "disagree on LIVE_SLOTS"
restore kubernetes/apps/infrastructure/platform-access/pg-sync.yaml

edit kubernetes/apps/trueswarm-e2e-tokens/token-sync.yaml \
  's.replace(chr(34) + "1 2 3 4 5 6" + chr(34), chr(34) + "1 2 3 5 6" + chr(34))'
expect_fail "the e2e token sync dropping a live slot from both copies" "DIFF"
restore kubernetes/apps/trueswarm-e2e-tokens/token-sync.yaml

edit kubernetes/apps/trueswarm-e2e-tokens/token-sync.yaml \
  's.replace(chr(34) + "1 2 3 4 5 6" + chr(34), chr(34) + "1 2 3 5 6" + chr(34), 1)'
expect_fail "the e2e token sync CronJob and bootstrap Job disagreeing" "disagree on LIVE_SLOTS"
restore kubernetes/apps/trueswarm-e2e-tokens/token-sync.yaml

edit kubernetes/apps/infrastructure/platform-access/pg-sync.yaml \
  's.replace("                - { name: RETIRED_SLOTS, value: " + chr(34) + "7 8" + chr(34) + " }", "", 1)'
expect_fail "one RETIRED_SLOTS env entry deleted" "RETIRED_SLOTS env entries, expected 2"
restore kubernetes/apps/infrastructure/platform-access/pg-sync.yaml

edit kubernetes/apps/infrastructure/security/openbao/k8stoken-sync.yaml \
  's.replace("    for _n in (1, 2, 3, 4, 5, 6):", "    for _n in LIVE:  # reformatted away from a literal")'
expect_fail "the sync loop reformatted" "no match for"
restore kubernetes/apps/infrastructure/security/openbao/k8stoken-sync.yaml

edit ansible/group_vars/dev_workers.yml 's.replace("dev_worker_gitea_users:", "dev_worker_gitea_logins:", 1)'
expect_fail "the Gitea login list renamed away" "no match for"
restore ansible/group_vars/dev_workers.yml

# Valid YAML naming the same four logins: the text reader still refuses a shape it does not parse.
edit ansible/group_vars/dev_workers.yml \
  's.replace("dev_worker_gitea_users:\n" + "".join("  - dev-worker-%d-bot\n" % n for n in (1, 2, 3, 4, 5, 6)), "dev_worker_gitea_users: [" + ", ".join("dev-worker-%d-bot" % n for n in (1, 2, 3, 4, 5, 6)) + "]\n", 1)'
expect_fail "the Gitea login list reflowed to a flow list" "must be a block list"
restore ansible/group_vars/dev_workers.yml

edit ansible/group_vars/dev_workers.yml 's.replace("  - dev-worker-4-bot\n", "  - dev-worker-4-bot\n  - dev-worker-bot\n", 1)'
expect_fail "a non-slot login inside the Gitea login list" "unparsable dev_worker_gitea_users entry"
restore ansible/group_vars/dev_workers.yml

edit ansible/group_vars/dev_workers.yml 's.replace("  - dev-worker-4-bot\n", "  - dev-worker-4-bot\n  - dev-worker-4-bot\n", 1)'
expect_fail "a slot's Gitea login listed twice" "names a slot twice"
restore ansible/group_vars/dev_workers.yml

edit ansible/group_vars/dev_workers.yml 's + "dev_worker_gitea_users:\n  - dev-worker-1-bot\n"'
expect_fail "the Gitea login list defined twice" "duplicate key"
restore ansible/group_vars/dev_workers.yml

# YAML keeps the LAST definition, so a quoted duplicate would hand Ansible an empty list.
edit ansible/group_vars/dev_workers.yml 's + chr(34) + "dev_worker_gitea_users" + chr(34) + ": []\n"'
expect_fail "a double-quoted second definition of the Gitea login list" "duplicate key"
restore ansible/group_vars/dev_workers.yml

edit ansible/group_vars/dev_workers.yml 's + chr(39) + "dev_worker_gitea_users" + chr(39) + " : []\n"'
expect_fail "a single-quoted second definition of the Gitea login list" "duplicate key"
restore ansible/group_vars/dev_workers.yml

# Spellings no text match sees: an explicit `? key`, and a quoted key with an escape (chr(92) = \).
edit ansible/group_vars/dev_workers.yml 's + "? dev_worker_gitea_users\n: []\n"'
expect_fail "an explicit-key second definition of the Gitea login list" "duplicate key"
restore ansible/group_vars/dev_workers.yml

edit ansible/group_vars/dev_workers.yml 's + chr(34) + "dev_worker_gitea_" + chr(92) + "u0075sers" + chr(34) + ": []\n"'
expect_fail "an escaped quoted second definition of the Gitea login list" "duplicate key"
restore ansible/group_vars/dev_workers.yml

# Exact login spelling: each of these is a DIFFERENT Gitea account (or a different string) from slot 4's.
for bad in 'dev-worker-04-bot' 'dev-worker-4-bot#typo' 'dev-worker-4-bot-x' 'dev-worker-4-bot x' \
           'dev-worker-0-bot'; do
  edit ansible/group_vars/dev_workers.yml "s.replace('  - dev-worker-4-bot\n', '  - $bad\n', 1)"
  expect_fail "a non-canonical Gitea login: $bad" "unparsable dev_worker_gitea_users entry"
  restore ansible/group_vars/dev_workers.yml
done
edit ansible/group_vars/dev_workers.yml \
  's.replace("  - dev-worker-4-bot\n", "  - " + chr(34) + "dev-worker-4-bot" + chr(34) + "\n", 1)'
expect_fail "a quoted Gitea login" "unparsable dev_worker_gitea_users entry"
restore ansible/group_vars/dev_workers.yml

edit ansible/group_vars/dev_workers.yml 's.replace("  - dev-worker-4-bot\n", "    - dev-worker-4-bot\n", 1)'
expect_fail "Gitea login entries indented inconsistently" "indented inconsistently"
restore ansible/group_vars/dev_workers.yml

# Ansible's own tags elsewhere in the file (a vaulted secret, an unsafe string) must not break the decoder.
edit ansible/group_vars/dev_workers.yml \
  's + "some_secret: !vault |\n  $ANSIBLE_VAULT;1.1;AES256\n  61626364\nraw_text: !unsafe " + chr(39) + "{{ x }}" + chr(39) + "\n"'
run_check || fail "a !vault / !unsafe value elsewhere in group_vars must not break the check"
echo "  ok  !vault and !unsafe values elsewhere in the file are read as plain scalars"
restore ansible/group_vars/dev_workers.yml

# ...and a real YAML comment after the login is still slot 4.
edit ansible/group_vars/dev_workers.yml 's.replace("  - dev-worker-4-bot\n", "  - dev-worker-4-bot  # canary\n", 1)'
run_check || fail "a Gitea login followed by a YAML comment must still pass"
echo "  ok  a Gitea login followed by a YAML comment is still slot 4"
restore ansible/group_vars/dev_workers.yml

echo "[D] a slot that is both live and retired fails"
edit kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml \
  's.replace("RETIRED_SLOTS=" + chr(34) + "dev-worker-7 dev-worker-8" + chr(34), "RETIRED_SLOTS=" + chr(34) + "dev-worker-4 dev-worker-7 dev-worker-8" + chr(34), 1)'
edit kubernetes/apps/infrastructure/platform-access/pg-sync.yaml \
  's.replace("{ name: RETIRED_SLOTS, value: " + chr(34) + "7 8" + chr(34) + " }", "{ name: RETIRED_SLOTS, value: " + chr(34) + "4 7 8" + chr(34) + " }")'
expect_fail "slot 4 listed as both live and retired" "both live and retired"
restore kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml
restore kubernetes/apps/infrastructure/platform-access/pg-sync.yaml

echo "[E] a project-scoped grant must name only live slots"
# 99 is far above any slot ever provisioned (dev-worker-1..6, vmids 4201-4206), so it is never live;
# using it keeps these fixtures independent of whichever slots are live or retired at the time.
edit kubernetes/apps/clusters/ai/trueswarm-observer.yaml \
  's.replace("  name: platform-dw2\n", "  name: platform-dw99\n", 1)'
expect_fail "a per-project RoleBinding naming a retired slot" "STALE"
restore kubernetes/apps/clusters/ai/trueswarm-observer.yaml

edit kubernetes/apps/clusters/ai/trueswarm-observer.yaml \
  's.replace("  name: platform-dw2\n", "  name: " + chr(34) + "platform-dw99" + chr(34) + "\n", 1)'
expect_fail "a QUOTED retired-slot subject name" "STALE"
restore kubernetes/apps/clusters/ai/trueswarm-observer.yaml

edit kubernetes/apps/clusters/ai/trueswarm-observer.yaml \
  's.replace("  name: platform-dw2\n", "  name:    platform-dw99\n", 1)'
expect_fail "a retired-slot subject with extra whitespace" "STALE"
restore kubernetes/apps/clusters/ai/trueswarm-observer.yaml

edit kubernetes/apps/clusters/ai/trueswarm-observer.yaml \
  's.replace("- kind: ServiceAccount\n  name: platform-dw2\n  namespace: platform-access\n", "- { apiGroup: rbac.authorization.k8s.io, kind: User, name: system:serviceaccount:platform-access:platform-dw99 }\n", 1)'
expect_fail "a retired slot as a kind: User subject" "STALE"
restore kubernetes/apps/clusters/ai/trueswarm-observer.yaml

edit kubernetes/apps/clusters/ai/trueswarm-admin-observer.yaml \
  's.replace("  name: platform-dw2\n", "  name: platform-dw99\n", 1)'
expect_fail "the admin observer's RoleBinding naming a non-live slot" "STALE"
restore kubernetes/apps/clusters/ai/trueswarm-admin-observer.yaml

# A purpose-named grant in platform-access/rbac.yaml (relay-r0-observer-dw4 shape) is not one of the
# observer RoleBindings the equality comparison parses — the reference scan is what must catch it.
edit kubernetes/apps/infrastructure/platform-access/rbac.yaml \
  's + "---\nkind: RoleBinding\nmetadata:\n  name: purpose-grant-dw99\n  namespace: flux-system\nsubjects:\n  - { kind: ServiceAccount, name: platform-dw99, namespace: platform-access }\n"'
expect_fail "a purpose-named RoleBinding in platform-access/rbac.yaml naming a non-live slot" "STALE"
restore kubernetes/apps/infrastructure/platform-access/rbac.yaml

edit kubernetes/apps/clusters/ai/trueswarm-observer.yaml \
  's + "# name: platform-dw99 (a comment, not a subject)\n"'
run_check || fail "a COMMENT naming a non-live slot must not fail the check"
echo "  ok  a comment naming a non-live slot is ignored"
restore kubernetes/apps/clusters/ai/trueswarm-observer.yaml

echo "[F] a complete retirement of slot 4 passes"
RBAC=kubernetes/apps/infrastructure/platform-access/rbac.yaml
PGSYNC=kubernetes/apps/infrastructure/platform-access/pg-sync.yaml
K8STOKEN=kubernetes/apps/infrastructure/security/openbao/k8stoken-sync.yaml
PROVISION=kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml
HELMTEST=kubernetes/apps/infrastructure/helmtest/namespaces.yaml
TOFU=kubernetes/infra/dev-workers/variables.tf
INVENTORY=inventory/hosts.yml
TS=kubernetes/apps/clusters/ai/trueswarm-observer.yaml
TSA=kubernetes/apps/clusters/ai/trueswarm-admin-observer.yaml
E2E=kubernetes/apps/trueswarm-e2e-tokens/token-sync.yaml
GROUPVARS=ansible/group_vars/dev_workers.yml
# edit_all <file> <old> <new> <expected count>: replace every occurrence; N+ means at least N.
edit_all() {
  "$PY" - "$WORK/$1" "$2" "$3" "$4" <<'PY' || fail "[F] fixture edit did not match: $1"
import io, sys
path, old, new, count = sys.argv[1], sys.argv[2].encode().decode("unicode_escape"), sys.argv[3].encode().decode("unicode_escape"), sys.argv[4]
n = int(count.rstrip("+"))
s = io.open(path, encoding="utf-8", newline="").read()
if (s.count(old) < n if count.endswith("+") else s.count(old) != n):
    sys.exit("%s: expected %s x %r, found %d" % (path, count, old, s.count(old)))
io.open(path, "w", encoding="utf-8", newline="").write(s.replace(old, new))
PY
}
edit_all "$RBAC" 'apiVersion: v1\nkind: ServiceAccount\nmetadata: { name: platform-dw4, namespace: platform-access }\nautomountServiceAccountToken: false\n---\n' '' 1
edit_all "$RBAC" ', "platform-dw4"' '' 1
# Three permanent observer subjects plus any project-scoped grants (e.g. temporary Relay R0).
# A COMPLETE retirement removes all of them, including after the temporary grant is removed.
edit_all "$RBAC" '  - { kind: ServiceAccount, name: platform-dw4, namespace: platform-access }\n' '' '3+'
edit_all "$PGSYNC" 'value: "1 2 3 4 5 6"' 'value: "1 2 3 5 6"' 2
edit_all "$PGSYNC" 'value: "7 8"' 'value: "4 7 8"' 2
edit_all "$K8STOKEN" 'for _n in (1, 2, 3, 4, 5, 6):' 'for _n in (1, 2, 3, 5, 6):' 1
edit_all "$PROVISION" 'for host in dev-worker-1 dev-worker-2 dev-worker-3 dev-worker-4 dev-worker-5 dev-worker-6; do' 'for host in dev-worker-1 dev-worker-2 dev-worker-3 dev-worker-5 dev-worker-6; do' 1
edit_all "$PROVISION" 'RETIRED_SLOTS="dev-worker-7 dev-worker-8"' 'RETIRED_SLOTS="dev-worker-4 dev-worker-7 dev-worker-8"' 1
edit_all "$HELMTEST" 'kind: Namespace\nmetadata:\n  name: helmtest-dw4\n' 'kind: Namespace\nmetadata:\n  name: helmtest-retired\n' 1
edit_all "$TOFU" '"dev-worker-4" = {' '"retired-4" = {' 1
edit_all "$INVENTORY" '        dev-worker-4:\n' '' 1
edit_all "$TS" '- kind: ServiceAccount\n  name: platform-dw4\n  namespace: platform-access\n' '' 1
edit_all "$TSA" '- kind: ServiceAccount\n  name: platform-dw4\n  namespace: platform-access\n' '' 1
edit_all "$E2E" '{ name: LIVE_SLOTS, value: "1 2 3 4 5 6" }' '{ name: LIVE_SLOTS, value: "1 2 3 5 6" }' 2
edit_all "$GROUPVARS" '  - dev-worker-4-bot\n' '' 1
run_check || fail "a complete retirement of slot 4 must pass"
grep -q "live slots (reference): \[1, 2, 3, 5, 6\]" "$WORK/.out" || fail "[F] the retirement did not take effect"
grep -q "retired slots (reference): \[4, 7, 8\]" "$WORK/.out" || fail "[F] slot 4 is not recorded as retired"
echo "  ok  retiring slot 4 everywhere goes green (live [1, 2, 3, 5, 6], retired [4, 7, 8])"
for f in "$RBAC" "$PGSYNC" "$K8STOKEN" "$PROVISION" "$HELMTEST" "$TOFU" "$INVENTORY" "$TS" "$TSA" "$E2E" "$GROUPVARS"; do restore "$f"; done

run_check || fail "the tree must pass again after every fixture is restored"
echo "test-check-slot-enumerations: OK (mismatch, removal, reformat and live/retired overlap all fail closed)"
