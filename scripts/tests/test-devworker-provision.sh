#!/bin/bash
# Dry-run of the openbao-devworker-provision script (the ConfigMap in
# kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml) under the Job's OWN
# image (busybox sh + the real `bao` binary shadowed by a stub on PATH), against canned OpenBao
# answers. It proves the RETIRED_SLOTS step's contract without a vault:
#   A. run 1: every SecretID accessor of the retired role destroyed, ONLY the tokens whose metadata
#      names that role revoked, role + policy deleted, the KV subtree purged RECURSIVELY (a nested
#      folder `sub1/` with a leaf under it, plus a flat leaf), a seed named after the retired slot
#      skipped, the live slots still upserted; run 2: converged — nothing destroyed again, exit 0;
#      and NO credential value ever reaches stdout/stderr (the stub plants a canary secret-id value).
#   B. partial failure: `bao policy delete` fails once AFTER the role was deleted -> run 1 exits
#      non-zero; run 2 (role already absent) still deletes the policy — cleanup is resumable and is
#      never reported "converged" while something is left.
#   C. a token-accessor listing failure aborts the run BEFORE the role is deleted (never "0 tokens
#      revoked" on a failed enumeration); D. the same for the secret-id listing; E. a failed KV
#      listing aborts the run (the KV purge is never reported done) and the rerun purges the subtree.
#   Two retired slots (5/6 from 2026-09-23 to 2026-12-28, 7/8 since): dev-worker-7 is the already-converged one — its
#   role is gone, so the secret-id listing answers AppRole's 400 `role "…" does not exist` (the shape
#   every day-2 production run takes; it crashed the Job on 2026-09-21 until #816's guard) and the
#   KV subtree lists as `{}`; nothing to destroy, yet its unconditional role/policy deletes must
#   still be issued and it must be reported converged. dev-worker-8 has material to revoke. The fault markers
#   (policy delete, secret-id/KV listings) are scoped to dev-worker-8's calls so each scenario
#   still exercises the slot that has something to lose.
#   The stub mimics the real CLI surface: generic `bao list` rejects `-mount` (only `bao kv list`
#   takes it), so a traversal built on the wrong command fails the test instead of passing it.
# Requires docker (the manifests CI job has it). Exit non-zero on the first broken expectation.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MANIFEST="$REPO_ROOT/kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

IMAGE="$(sed -n 's/^ *image: *\(quay.io\/openbao\/openbao:[^ ]*\).*/\1/p' "$MANIFEST" | head -1)"
[ -n "$IMAGE" ] || { echo "cannot find the Job image in $MANIFEST" >&2; exit 1; }

# python3 on the runner, python on the operator's Windows Git Bash (same fallback as manifest-lint.sh)
PY=python3; command -v python3 >/dev/null 2>&1 || PY=python
"$PY" - "$MANIFEST" "$WORK/provision.sh" <<'PY'
import sys, yaml
manifest, out = sys.argv[1:3]
docs = [d for d in yaml.safe_load_all(open(manifest, encoding="utf-8")) if d]
cm = next(d for d in docs if d.get("kind") == "ConfigMap" and "provision.sh" in d.get("data", {}))
open(out, "w", encoding="utf-8", newline="\n").write(cm["data"]["provision.sh"])
PY

mkdir -p "$WORK/stub" "$WORK/seeds"
echo '{"gitea_pat":"x"}' > "$WORK/seeds/common.json"
echo '{"strive_test_user":"x"}' > "$WORK/seeds/dev-worker-3.json"
echo '{"stale":"x"}' > "$WORK/seeds/dev-worker-8.json"   # names a retired slot: must be skipped

# The stub answers like bao 2.6.x would (JSON lists, "No value found" for empty/absent paths, a role
# that disappears once deleted, KV entries that disappear once their metadata is deleted, a folder
# listed as `sub1/`) and logs every call to /state/calls.log. Fault injection via marker files in
# /state: FAIL_POLICY_DELETE_ONCE, FAIL_ACCESSOR_LIST_ONCE, FAIL_SID_LIST_ONCE, FAIL_KV_LIST_ONCE. The canary CANARY-SECRET-ID-VALUE is what
# a `bao write .../secret-id` response would carry; nothing in the provision script may print it.
cat > "$WORK/stub/bao" <<'STUB'
#!/bin/sh
STATE=/state; LOG=/state/calls.log
echo "bao $*" >> "$LOG"
nvf() { echo "No value found at $1" >&2; exit 2; }
# `bao ... -format=json` renders that same condition as an EMPTY JSON object on STDOUT, still
# exiting non-zero. The KV listing of a purged subtree does exactly this on the real thing.
jvf() { echo "{}"; exit 2; }
case "$1 $2" in
  "token lookup")
    case "$*" in
      *"-accessor t2"*) echo '{"data": {"accessor": "t2", "meta": {"role_name": "dev-worker-8"}}}' ;;
      *"-accessor t3"*) echo "token not found" >&2; exit 2 ;;   # expired between list and lookup
      *"-accessor "*)   echo '{"data": {"accessor": "tX", "meta": {"role_name": "dev-worker-1"}}}' ;;
      *) echo '{"data": {"id": "root"}}' ;;
    esac ;;
  "auth list") echo '{"approle/": {"type": "approle"}}' ;;
  "policy write") [ "$4" = "-" ] && cat > "$STATE/policy-$3"; exit 0 ;;   # keep each policy body for assertions
  "token revoke") touch "$STATE/tok-gone-$4"; exit 0 ;;   # a revoked accessor leaves the list
  "policy delete")
    # the fault marker and the "gone" marker belong to dev-worker-8 (the slot with material to
    # revoke); dev-worker-7's policy delete is the unconditional no-op of a converged slot
    if [ "$3" = dev-worker-8 ] && [ -f "$STATE/FAIL_POLICY_DELETE_ONCE" ]; then rm -f "$STATE/FAIL_POLICY_DELETE_ONCE"; echo "Error deleting policy: connection reset" >&2; exit 2; fi
    [ "$3" = dev-worker-8 ] && touch "$STATE/policy-gone"; exit 0 ;;
  "write "*)
    case "$2" in
      auth/approle/role/*/secret-id) echo '{"data": {"secret_id": "CANARY-SECRET-ID-VALUE", "secret_id_accessor": "acc-new"}}' ;;
      auth/approle/role/dev-worker-8/secret-id-accessor/destroy) touch "$STATE/sids-gone-${3#secret_id_accessor=}"; exit 0 ;;
      *) exit 0 ;;
    esac ;;
  "delete auth/approle/role/dev-worker-8") touch "$STATE/role-gone"; exit 0 ;;
  "delete auth/approle/role/dev-worker-7") touch "$STATE/role7-gone"; exit 0 ;;   # already-converged slot: 204 on absence
  "list -format=json")   # generic list: `bao list -format=json <path>` — NO -mount flag here
    case "$3" in
      -mount*|-*) echo "flag provided but not defined: ${3%%=*}" >&2; exit 1 ;;
      auth/approle/role/dev-worker-7/secret-id)   # the converged slot: its role is already gone — AppRole's 400
        echo "Error listing $3: Error making API request." >&2
        echo "Code: 400. Errors:" >&2
        echo "* role \"dev-worker-7\" does not exist" >&2
        exit 2 ;;
      auth/approle/role/dev-worker-8/secret-id)
        if [ -f "$STATE/FAIL_SID_LIST_ONCE" ]; then rm -f "$STATE/FAIL_SID_LIST_ONCE"; echo "Error listing $3: connection refused" >&2; exit 2; fi
        # A CONVERGED retirement: the role itself is gone, so this listing is a 400 with OpenBao's
        # own wording — NOT "no value found". Measured live 2026-09-21 on a vault where slot 6 had
        # already been retired; the run aborted here on every daily pass until the guard learned it.
        if [ -f "$STATE/role-gone" ]; then
          echo "Error listing $3: Error making API request." >&2
          echo "Code: 400. Errors:" >&2
          echo "* role \"dev-worker-8\" does not exist" >&2
          exit 2
        fi
        { [ -f "$STATE/sids-gone-acc1" ] && [ -f "$STATE/sids-gone-acc2" ]; } && nvf "$3" || echo '["acc1", "acc2"]' ;;
      auth/token/accessors)
        if [ -f "$STATE/FAIL_ACCESSOR_LIST_ONCE" ]; then rm -f "$STATE/FAIL_ACCESSOR_LIST_ONCE"; echo "Error listing auth/token/accessors: Vault is sealed" >&2; exit 2; fi
        [ -f "$STATE/tok-gone-t2" ] && echo '["t1", "t3"]' || echo '["t1", "t2", "t3"]' ;;
      *) nvf "$3" ;;
    esac ;;
  "kv list")             # KV v2: `bao kv list -format=json -mount=af <path>`
    [ "$3" = "-format=json" ] && [ "$4" = "-mount=af" ] || { echo "stub: unexpected kv list form: $*" >&2; exit 3; }
    case "$5" in
      dev-workers/dev-worker-8/)
        if [ -f "$STATE/FAIL_KV_LIST_ONCE" ]; then rm -f "$STATE/FAIL_KV_LIST_ONCE"; echo "Error listing af/metadata/$5: Vault is sealed" >&2; exit 2; fi
        # a process that dies without writing anything: NOT evidence of an empty listing
        if [ -f "$STATE/FAIL_KV_LIST_SILENT" ]; then rm -f "$STATE/FAIL_KV_LIST_SILENT"; exit 2; fi
        { [ -f "$STATE/kv-flat-gone" ] && [ -f "$STATE/kv-sub-gone" ]; } && jvf || echo '["flat", "sub1/"]' ;;
      dev-workers/dev-worker-8/sub1/) [ -f "$STATE/kv-sub-gone" ] && jvf || echo '["credential"]' ;;
      # `kv list` is always -format=json here, and that renders an absent path as `{}` — the plain
      # text form below belongs to the generic `bao list` arm, where the wording is unobserved and
      # the guard's legacy branch still covers it.
      *) jvf ;;
    esac ;;
  "kv metadata")
    case "$3 $4 $5" in
      "get -mount=af dev-workers/dev-worker-8") [ -f "$STATE/kv-gone" ] && exit 2 || exit 0 ;;
      "get -mount=af dev-workers/dev-worker-8/sub1") exit 2 ;;  # a pure folder, not a secret
      "get -mount=af dev-workers/dev-worker-7") exit 2 ;;       # the converged slot: nothing there
      "delete -mount=af dev-workers/dev-worker-8/flat") touch "$STATE/kv-flat-gone"; exit 0 ;;
      "delete -mount=af dev-workers/dev-worker-8/sub1/credential") touch "$STATE/kv-sub-gone"; exit 0 ;;
      "delete -mount=af dev-workers/dev-worker-8") touch "$STATE/kv-gone"; exit 0 ;;
      *) echo "stub: unexpected kv metadata op: $*" >&2; exit 3 ;;
    esac ;;
  "kv get")
    # dev-worker-3 exists once the seed loop has created it, so the moved-fields strip patches it
    if [ "$4" = dev-workers/dev-worker-3 ] && [ -f "$STATE/dw3-exists" ]; then
      # FAIL_DW3_PROBE: the moved-fields probe (the first probe AFTER the seed created the path) fails
      [ -f "$STATE/FAIL_DW3_PROBE" ] && { echo "Error reading af/data/dev-workers/dev-worker-3: permission denied" >&2; exit 2; }
      exit 0
    fi
    # common exists once the seed loop has created it, so its moved-fields strip (the retired shared
    # dev-worker-bot Gitea fields) patches it too
    if [ "$4" = dev-workers/common ] && [ -f "$STATE/common-exists" ]; then exit 0; fi
    nvf "af/data/$4" ;;
  "patch af/data/dev-workers/dev-worker-3")   # KV-v2 merge patch, JSON body on stdin
    [ "$3" = "-" ] || { echo "stub: patch without stdin body: $*" >&2; exit 3; }
    cat >> "$STATE/patch-body"; echo >> "$STATE/patch-body"; exit 0 ;;
  "patch af/data/dev-workers/common")
    [ "$3" = "-" ] || { echo "stub: patch without stdin body: $*" >&2; exit 3; }
    cat >> "$STATE/patch-body-common"; echo >> "$STATE/patch-body-common"; exit 0 ;;
  "kv put"|"kv patch")
    case "$*" in *" dev-workers/dev-worker-3 "*) touch "$STATE/dw3-exists" ;; esac
    case "$*" in *" dev-workers/common "*) touch "$STATE/common-exists" ;; esac
    exit 0 ;;
  *) echo "stub: unhandled: bao $*" >&2; exit 3 ;;
esac
STUB
chmod +x "$WORK/stub/bao"

# Docker Desktop from Git Bash needs a Windows-style host path and no MSYS path mangling.
HOSTWORK="$WORK"
if command -v cygpath >/dev/null 2>&1; then HOSTWORK="$(cygpath -m "$WORK")"; export MSYS_NO_PATHCONV=1; fi

# The image runs as its own `openbao` user (uid 100) and mktemp dirs are 0700: open the scratch tree
# for reading and the state dir for the stub's call log and fault markers.
mkdir -p "$WORK/state"
chmod 755 "$WORK" "$WORK/stub" "$WORK/seeds" "$WORK/stub/bao"
chmod 644 "$WORK/provision.sh" "$WORK/seeds"/*.json
chmod 777 "$WORK/state"

run() {  # prints the script's combined output; returns its exit status
  docker run --rm -v "$HOSTWORK:/w" -v "$HOSTWORK/state:/state" -e BAO_TOKEN=stub -e BAO_ADDR=http://stub \
    --entrypoint /bin/sh "$IMAGE" -c '
      export PATH=/w/stub:$PATH
      sed "s#SEED_DIR=/etc/openbao-devworker-seeds#SEED_DIR=/w/seeds#" /w/provision.sh > /tmp/p.sh
      sh /tmp/p.sh 2>&1'
}
reset_state() { rm -rf "$WORK/state"; mkdir -p "$WORK/state"; chmod 777 "$WORK/state"; }
expect() { grep -qF -- "$2" <<<"$1" || { echo "MISSING: $2" >&2; exit 1; }; }
forbid() { grep -qF -- "$2" <<<"$1" && { echo "FORBIDDEN: $2" >&2; exit 1; } || true; }
count()  { grep -cF -- "$2" <<<"$1" || true; }
forbid_line() { grep -qxF -- "$2" <<<"$1" && { echo "FORBIDDEN LINE: $2" >&2; exit 1; } || true; }

# ---- A. happy path, then convergence -------------------------------------------------------------
reset_state
out1="$(run)"; rc1=$?; echo "$out1" | sed 's/^/  A1: /'; [ "$rc1" = 0 ] || { echo "run A1 exit $rc1" >&2; exit 1; }
out2="$(run)"; rc2=$?; echo "$out2" | sed 's/^/  A2: /'; [ "$rc2" = 0 ] || { echo "run A2 exit $rc2" >&2; exit 1; }
calls="$(cat "$WORK/state/calls.log")"
expect "$out1" "retired dev-worker-8: 2 secret-id accessors destroyed, 1 tokens revoked, role/policy deleted"
expect "$out1" "retired dev-worker-7: converged (no secret-ids, no tokens; role/policy/KV absent)"
expect "$out1" "dev-worker-7: role already absent; nothing to enumerate at auth/approle/role/dev-worker-7/secret-id"
expect "$out2" "retired dev-worker-7: converged (no secret-ids, no tokens; role/policy/KV absent)"
expect "$out1" "retired KV leaf dev-workers/dev-worker-8/flat: metadata deleted"
expect "$out1" "retired KV leaf dev-workers/dev-worker-8/sub1/credential: metadata deleted"
expect "$out1" "retired KV dev-workers/dev-worker-8: metadata deleted"
expect "$out1" "seed dev-worker-8.json names a retired slot; skipped"
expect "$out1" "devworker provision complete"
# Reviewer VMs: each policy reads the codex projection and ONLY its own packaged-reviewer document,
# and each role issues periodic tokens capped by an explicit max TTL (token_max_ttl cannot cap them).
for host in reviewer-1 reviewer-2; do
  other=$([ "$host" = reviewer-1 ] && echo reviewer-2 || echo reviewer-1)
  pol="$(cat "$WORK/state/policy-$host")"
  expect "$pol" 'path "af/data/dev-workers/codex-auth" { capabilities = ["read"] }'
  expect "$pol" "path \"af/data/reviewers/$host\" { capabilities = [\"read\"] }"
  forbid "$pol" "af/data/reviewers/$other"
  forbid "$pol" "af/metadata/reviewers"
  [ "$(grep -c '^path ' <<<"$pol")" = 2 ] || { echo "reviewer policy $host has extra grants" >&2; exit 1; }
  expect "$calls" "bao write auth/approle/role/$host token_policies=$host token_period=72h token_explicit_max_ttl=720h secret_id_ttl=0 secret_id_num_uses=0"
done
forbid "$(grep -F 'auth/approle/role/reviewer-' <<<"$calls")" " token_max_ttl="   # reviewers: explicit cap only
# The operator VM (owner decision 2026-12-28): its own admin document and the two estate paths of the tofu
# credentials, read only, data paths only; nothing under af/dev-workers (no slot document, no codex
# projection), no list or metadata. The reviewers' AppRole shape, explicit cap included.
pol="$(cat "$WORK/state/policy-dev-operator")"
expect "$pol" 'path "af/data/operator-hosts/dev-operator" { capabilities = ["read"] }'
expect "$pol" 'path "af/data/estate/proxmox" { capabilities = ["read"] }'
expect "$pol" 'path "af/data/estate/cloudflare" { capabilities = ["read"] }'
forbid "$pol" "dev-workers"
forbid "$pol" "metadata"
forbid "$pol" '"list"'
[ "$(grep -c '^path ' <<<"$pol")" = 3 ] || { echo "dev-operator policy has extra or missing grants" >&2; echo "$pol" >&2; exit 1; }
expect "$calls" "bao write auth/approle/role/dev-operator token_policies=dev-operator token_period=72h token_explicit_max_ttl=720h secret_id_ttl=0 secret_id_num_uses=0"
[ "$(count "$calls" 'bao write auth/approle/role/dev-operator ')" = 2 ] || { echo "dev-operator role not written on both runs" >&2; exit 1; }
forbid "$(cat "$WORK/state/policy-k8stoken-sync")" "dev-operator"   # no sync writes into the operator's paths
forbid "$calls" "bao kv put -cas=0 -mount=af operator-hosts/"         # the Job never seeds the admin document
forbid "$calls" "bao kv patch -mount=af operator-hosts/"
forbid "$calls" "bao write auth/approle/role/dev-worker-1 token_policies=dev-worker-1 token_period=72h token_explicit_max_ttl"
expect "$out1" "moved fields stripped from dev-workers/dev-worker-3: strive_test_user strive_test_password"
expect "$out2" "moved fields stripped from dev-workers/dev-worker-3: strive_test_user strive_test_password"
# field NAMES nulled, nothing else in the body; issued on both runs (idempotent)
[ "$(grep -cxF '{"data":{"strive_test_user":null,"strive_test_password":null}}' "$WORK/state/patch-body")" = 2 ]   || { echo "moved-fields patch body wrong or not issued on both runs" >&2; cat "$WORK/state/patch-body" >&2; exit 1; }
# The SECOND MOVED_FIELDS record (multi-line value): the retired shared dev-worker-bot Gitea fields leave
# common on both runs, exactly those three names nulled and nothing else (worker identities, Phase 5).
expect "$out1" "moved fields stripped from dev-workers/common: gitea_pat gitea_repo_pat gitea_package_pat"
expect "$out2" "moved fields stripped from dev-workers/common: gitea_pat gitea_repo_pat gitea_package_pat"
[ "$(grep -cxF '{"data":{"gitea_pat":null,"gitea_repo_pat":null,"gitea_package_pat":null}}' "$WORK/state/patch-body-common")" = 2 ]   || { echo "common moved-fields patch body wrong or not issued on both runs" >&2; cat "$WORK/state/patch-body-common" >&2; exit 1; }
expect "$out2" "retired dev-worker-8: converged (no secret-ids, no tokens; role/policy/KV absent)"
expect "$out2" "seed dev-worker-8.json names a retired slot; skipped"
expect "$out2" "devworker provision complete"
forbid "$out1$out2" "CANARY-SECRET-ID-VALUE"
expect "$calls" "bao write auth/approle/role/dev-worker-8/secret-id-accessor/destroy secret_id_accessor=acc1"
expect "$calls" "bao write auth/approle/role/dev-worker-8/secret-id-accessor/destroy secret_id_accessor=acc2"
expect "$calls" "bao token revoke -accessor t2"
forbid "$calls" "bao token revoke -accessor t1"
forbid "$calls" "bao token revoke -accessor t3"
forbid "$calls" "bao token revoke -mode"
expect "$calls" "bao kv metadata delete -mount=af dev-workers/dev-worker-8/sub1/credential"
# a folder entry is recursed into, never handed to `metadata delete` as a path (whole-line checks)
forbid_line "$calls" "bao kv metadata delete -mount=af dev-workers/dev-worker-8/sub1/"
forbid_line "$calls" "bao kv metadata delete -mount=af dev-workers/dev-worker-8/sub1"
[ "$(count "$calls" 'bao kv metadata delete -mount=af dev-workers/dev-worker-8/flat')" = 1 ] || { echo "flat leaf deleted != once" >&2; exit 1; }
[ "$(count "$calls" 'bao kv metadata delete -mount=af dev-workers/dev-worker-8/sub1/credential')" = 1 ] || { echo "nested leaf deleted != once" >&2; exit 1; }
[ "$(grep -c 'bao kv metadata delete -mount=af dev-workers/dev-worker-8$' "$WORK/state/calls.log")" = 1 ] || { echo "KV root metadata deleted != once" >&2; exit 1; }
# the deletes are unconditional and idempotent: both runs issue them, neither run fails on absence
[ "$(count "$calls" 'bao delete auth/approle/role/dev-worker-8')" = 2 ] || { echo "role delete not issued on both runs" >&2; exit 1; }
[ "$(count "$calls" 'bao policy delete dev-worker-8')" = 2 ] || { echo "policy delete not issued on both runs" >&2; exit 1; }
[ "$(count "$calls" 'bao delete auth/approle/role/dev-worker-7')" = 2 ] || { echo "converged slot: role delete not issued on both runs" >&2; exit 1; }
[ "$(count "$calls" 'bao policy delete dev-worker-7')" = 2 ] || { echo "converged slot: policy delete not issued on both runs" >&2; exit 1; }
forbid "$calls" "bao write auth/approle/role/dev-worker-7/secret-id-accessor/destroy"
forbid "$calls" "bao kv patch -mount=af dev-workers/dev-worker-8"
forbid "$calls" "bao kv put -cas=0 -mount=af dev-workers/dev-worker-8 "
expect "$calls" "bao kv put -cas=0 -mount=af dev-workers/dev-worker-3"
for h in dev-worker-1 dev-worker-2 dev-worker-3 dev-worker-4 dev-worker-5 dev-worker-6; do expect "$calls" "bao write auth/approle/role/$h "; done
# Both sync-owned writers get a k8s-auth role on the same KV-write policy (ADR 0021 / ADR 0028).
expect "$calls" "bao write auth/kubernetes/role/k8stoken-sync bound_service_account_names=openbao-k8stoken-sync bound_service_account_namespaces=openbao token_policies=k8stoken-sync"
expect "$calls" "bao write auth/kubernetes/role/platform-pg-sync bound_service_account_names=openbao-platform-pg-sync bound_service_account_namespaces=strive-ailab token_policies=k8stoken-sync"
forbid "$calls" "bao write auth/approle/role/dev-worker-8 "
forbid "$calls" "bao policy write dev-worker-8"
forbid "$calls" "bao write auth/approle/role/dev-worker-7 "
forbid "$calls" "bao policy write dev-worker-7"

# ---- B. partial failure after the role delete: the rerun finishes the job -----------------------
reset_state; touch "$WORK/state/FAIL_POLICY_DELETE_ONCE"
set +e; outB1="$(run)"; rcB1=$?; set -e; echo "$outB1" | sed 's/^/  B1: /'
[ "$rcB1" != 0 ] || { echo "B1 must fail when the policy delete fails" >&2; exit 1; }
forbid "$outB1" "dev-worker-8: converged"   # the converged slot 7 may report itself; slot 8 must not
[ -f "$WORK/state/role-gone" ] || { echo "B1: the role should already be gone when the policy delete failed" >&2; exit 1; }
[ ! -f "$WORK/state/policy-gone" ] || { echo "B1: policy must not be gone yet" >&2; exit 1; }
outB2="$(run)"; echo "$outB2" | sed 's/^/  B2: /'
[ -f "$WORK/state/policy-gone" ] || { echo "B2 did not delete the policy left behind" >&2; exit 1; }
expect "$outB2" "devworker provision complete"

# ---- D. a failed secret-id listing aborts BEFORE anything irreversible -------------------------
reset_state; touch "$WORK/state/FAIL_SID_LIST_ONCE"
set +e; outD="$(run)"; rcD=$?; set -e; echo "$outD" | sed 's/^/  D: /'
[ "$rcD" != 0 ] || { echo "D must fail when the secret-id listing fails" >&2; exit 1; }
expect "$outD" "failed and was not a not-found; aborting"
[ ! -f "$WORK/state/role-gone" ] || { echo "D: the role must NOT be deleted after a failed secret-id enumeration" >&2; exit 1; }
forbid "$outD" "dev-worker-8: converged"   # the converged slot 7 may report itself; slot 8 must not

# ---- E. a failed KV listing aborts the run; the rerun purges the subtree -----------------------
reset_state; touch "$WORK/state/FAIL_KV_LIST_ONCE"
set +e; outE1="$(run)"; rcE1=$?; set -e; echo "$outE1" | sed 's/^/  E1: /'
[ "$rcE1" != 0 ] || { echo "E1 must fail when the KV listing fails" >&2; exit 1; }
forbid "$outE1" "retired KV dev-workers/dev-worker-8: metadata deleted"
forbid "$outE1" "dev-worker-8: converged"   # the converged slot 7 may report itself; slot 8 must not
[ ! -f "$WORK/state/kv-sub-gone" ] || { echo "E1: nothing under the subtree may be deleted after a failed listing" >&2; exit 1; }
outE2="$(run)"; echo "$outE2" | sed 's/^/  E2: /'
expect "$outE2" "retired KV leaf dev-workers/dev-worker-8/sub1/credential: metadata deleted"
expect "$outE2" "retired KV dev-workers/dev-worker-8: metadata deleted"
expect "$outE2" "devworker provision complete"

# ---- G. a non-zero exit with NO output must ABORT ------------------------------------------------
# `{}` is evidence of an empty listing; silence is not. A bao that is killed (OOM, SIGKILL, a broken
# wrapper) writes nothing, and treating that as "nothing to enumerate" would skip the purge while
# reporting success — the exact failure mode the `{}` branch must not be widened into.
reset_state; touch "$WORK/state/FAIL_KV_LIST_SILENT"
out1="$(run 2>&1)" && { echo "G: a silent non-zero listing must abort the run"; echo "$out1" >&2; exit 1; }
expect "$out1" "failed and was not a not-found; aborting"
forbid "$out1" "dev-workers/dev-worker-8/; nothing to enumerate"   # slot 7 (converged, `{}`) may say so; slot 8's silent failure must not
forbid "$out1" "devworker provision complete"
echo "G: a silent failure aborts instead of converging"

# ---- H. a failed moved-fields probe aborts the WHOLE run -----------------------------------------
# The strip loop must end the script, not just a subshell: no "complete" line, no patch issued.
reset_state; touch "$WORK/state/FAIL_DW3_PROBE"
outH="$(run 2>&1)" && { echo "H: a failed moved-fields probe must abort the run"; echo "$outH" >&2; exit 1; }
expect "$outH" "probe of dev-workers/dev-worker-3 failed and was not a not-found; aborting"
forbid "$outH" "moved fields stripped"
forbid "$outH" "devworker provision complete"
[ ! -s "$WORK/state/patch-body" ] || { echo "H: a patch was issued after the probe failed" >&2; exit 1; }
echo "H: a failed moved-fields probe aborts the run"

# ---- F. a CONVERGED retirement stays converged -------------------------------------------------
# Run 1 deletes the role; run 2 therefore gets OpenBao's 400 `role "..." does not exist` from every
# listing that names it. That must read as "nothing left to do" and the run must reach the seed
# loop. The estate's daily Job was red from the moment slot 6's retirement finished until this was
# fixed (2026-09-21) — nothing watches a Job that only runs itself.
reset_state
out1="$(run 2>&1)" || { echo "F: run 1 failed"; echo "$out1" >&2; exit 1; }
[ -f "$WORK/state/role-gone" ] || { echo "F: run 1 did not delete the role, so run 2 cannot exercise the 400 path" >&2; exit 1; }
out2="$(run 2>&1)" || { echo "F: run 2 (role already gone) aborted instead of converging"; echo "$out2" >&2; exit 1; }
# the 400 wording MUST appear — otherwise run 2 fell through the old "No value found" path and
# this scenario would pass without ever testing the guard (a vacuous pass, the very thing this
# suite exists to prevent).
# the WHOLE line, path included: a prefix-only match hid the fact that the message printed the
# command word (`list`) instead of the path it skipped.
expect "$out2" "dev-worker-8: role already absent; nothing to enumerate at auth/approle/role/dev-worker-8/secret-id"
expect "$out2" "devworker provision complete"
expect "$out2" "retired dev-worker-8: converged"
forbid "$out2" "failed and was not a not-found"
echo "F: a converged retirement does not abort the next run (and took the 400 path)"

# ---- C. a failed token-accessor listing aborts BEFORE anything irreversible ---------------------
reset_state; touch "$WORK/state/FAIL_ACCESSOR_LIST_ONCE"
set +e; outC="$(run)"; rcC=$?; set -e; echo "$outC" | sed 's/^/  C: /'
[ "$rcC" != 0 ] || { echo "C must fail when the accessor listing fails" >&2; exit 1; }
expect "$outC" "bao list -format=json auth/token/accessors failed and was not a not-found; aborting"
[ ! -f "$WORK/state/role-gone" ] || { echo "C: the role must NOT be deleted after a failed enumeration" >&2; exit 1; }
forbid "$outC" "0 tokens revoked"
forbid "$outC" "dev-worker-8: converged"   # the converged slot 7 may report itself; slot 8 must not

echo "test-devworker-provision: OK (recursive, resumable, fail-closed, silent about values)"
