#!/bin/bash
# Integration test of the OpenBao provision script for the Workbricks cell c1
# (kubernetes/apps/infrastructure/security/openbao/workbricks-c1-provision-job.yaml) under the Job's
# OWN image, against REAL `bao server -dev` instances started inside the container (kv-v2 at `af`,
# kubernetes auth enabled) -- no fake CLI:
#   1. first run: transit/ enabled; five ecdsa-p256 keys, not exportable, no plaintext backup,
#      deletion not allowed; seven policies equal to their pinned forms; seven roles bound to the
#      right ServiceAccounts and namespaces (the sandbox namespace in none); the three
#      workbricks-release roles (ADR 0051) audience-bound with their own token limits; nothing retired.
#   2. second run: everything re-asserted, the keys unchanged (still version 1).
#   3. role drift added by hand (namespace selector, audience, CIDRs, token TTLs/period/uses/type)
#      is cleared by the next run.
#   4. least privilege: each policy signs with its own keys only, reads public keys only, cannot
#      export, back up or rotate; the secrets policy reads af/workbricks/c1/* and nothing else. The
#      image signer signs with workbricks-c1-image/sha2-256 only (not the standby, not a cell key,
#      no verify), revokes itself, reads no KV; no cell policy signs an image; release-secrets
#      reads af/workbricks/release/* only, and the cell's secrets policy cannot.
#  3b. drift on the image-signer role (audience dropped, TTLs, uses, default policy) is reverted.
#   5. a policy changed by hand: REFUSED before anything is rewritten.
#   6. (fresh vault) a non-transit engine mounted at transit/: REFUSED, nothing written.
#   7. (fresh vault) a key pre-created exportable: REFUSED, no policy or role written.
#   8. (fresh vault) the retired workbricks-c1-signing policy + role as the previous Job version
#      wrote them: both deleted (role first), the app-control + audit roles in place; a re-run is a
#      no-op for the retirement.
#   9. (fresh vault) the retired policy changed by hand: REFUSED before any write.
#  10. the registry copy (ADR 0051, C5): af/estate/registry workbricks_ci_password reaches
#      af/workbricks/release/registry password when absent; an equal copy is not rewritten (KV version
#      unchanged, other fields kept); a rotated source is followed; a copy set by hand is put back; a
#      copy whose current version was soft-deleted or destroyed gets a new version (check-and-set); a
#      failed metadata lookup fails the Job without touching the copy; a missing source field fails
#      the Job and leaves the copy alone; neither seeded value ever appears in the Job's output, and
#      the global ci password never reaches the copy.
# Requires docker. Exit non-zero on the first broken expectation.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MANIFEST="$REPO_ROOT/kubernetes/apps/infrastructure/security/openbao/workbricks-c1-provision-job.yaml"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

IMAGE="$(sed -n 's/^ *image: *\(quay.io\/openbao\/openbao:[^ ]*\).*/\1/p' "$MANIFEST" | head -1)"
[ -n "$IMAGE" ] || { echo "cannot find the Job image in $MANIFEST" >&2; exit 1; }

PY=python3; command -v python3 >/dev/null 2>&1 || PY=python
"$PY" - "$MANIFEST" "$WORK/provision.sh" <<'PY'
import sys, yaml
manifest, out = sys.argv[1:3]
docs = [d for d in yaml.safe_load_all(open(manifest, encoding="utf-8")) if d]
cm = next(d for d in docs if d.get("kind") == "ConfigMap" and "provision.sh" in d.get("data", {}))
open(out, "w", encoding="utf-8", newline="\n").write(cm["data"]["provision.sh"])
PY

cat > "$WORK/driver.sh" <<'DRIVER'
set -eu
fail() { echo "FAIL: $*" >&2; exit 1; }
export BAO_ADDR=http://127.0.0.1:8200 BAO_TOKEN=root
SERVER=
fresh_vault() {
  if [ -n "$SERVER" ]; then kill "$SERVER"; wait "$SERVER" 2>/dev/null || true; fi
  bao server -dev -dev-root-token-id=root -dev-listen-address=127.0.0.1:8200 >/tmp/server.log 2>&1 &
  SERVER=$!
  i=0; until bao status >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 50 ] || fail "dev server did not start"; sleep 0.2; done
  bao secrets enable -path=af kv-v2 >/dev/null
  bao auth enable kubernetes >/dev/null
  # The registry document as the estate holds it: the global ci password beside workbricks-ci's.
  printf '%s' "$CI_SEED" | bao kv put -mount=af estate/registry ci_password=- >/dev/null
  printf '%s' "$WBCI_SEED" | bao kv patch -mount=af estate/registry workbricks_ci_password=- >/dev/null
}
CI_SEED=seed-global-ci-Qm4T7v
WBCI_SEED=seed-wbci-Hx82Lp
WBCI_ROTATED=seed-wbci-rotated-Vb51Nc
N=0
run() { N=$((N + 1)); sh /w/provision.sh >/tmp/run.$N 2>&1; }
expect() { grep -q "$2" /tmp/run.$1 || { cat /tmp/run.$1 >&2; fail "run $1: expected '$2'"; }; }
field() { bao read -field="$2" "auth/kubernetes/role/$1"; }
keyj() { bao read -format=json "transit/keys/$1"; }
KEYS="workbricks-c1-jwks-root workbricks-c1-release workbricks-c1-audit workbricks-c1-image workbricks-c1-image-standby"

fresh_vault
# 1. first run
run || { cat /tmp/run.$N >&2; fail "first run"; }
expect $N "transit engine enabled at transit/"
expect $N "policy workbricks-c1-gatekeeper absent"
expect $N "workbricks-c1 provisioning complete"
bao read -format=json sys/mounts/transit | grep -q '"type": "transit"' || fail "transit/ is not a transit engine"
for k in $KEYS; do
  j="$(keyj "$k")"
  for want in '"type": "ecdsa-p256"' '"exportable": false' '"allow_plaintext_backup": false' '"deletion_allowed": false' '"latest_version": 1'; do
    echo "$j" | grep -q "$want" || fail "key $k: expected $want"
  done
done
# The policies equal the *_DESIRED forms the script pins (evaluated from the script itself, so a
# DESIRED that later references its BASELINE still resolves).
norm() { sed -e 's/^[[:space:]]*#.*$//' | tr -d '[:space:]'; }
eval "$(grep -E '^(GK|APPCTL|AUDIT|SECRETS|IMAGE|RELSEC|FSTORE)_(BASELINE|DESIRED)=|^RETIRED_SIGN(_FORM)?=' /w/provision.sh)"
[ -n "$GK_DESIRED" ] && [ -n "$APPCTL_DESIRED" ] && [ -n "$AUDIT_DESIRED" ] && [ -n "$SECRETS_DESIRED" ] && [ -n "$RETIRED_SIGN_FORM" ] &&
  [ -n "$IMAGE_DESIRED" ] && [ -n "$RELSEC_DESIRED" ] && [ -n "$FSTORE_DESIRED" ] || fail "cannot find the pinned policy forms in the script"
[ "$(bao policy read workbricks-c1-gatekeeper | norm)" = "$GK_DESIRED" ] || fail "policy workbricks-c1-gatekeeper differs from GK_DESIRED"
[ "$(bao policy read workbricks-c1-app-control | norm)" = "$APPCTL_DESIRED" ] || fail "policy workbricks-c1-app-control differs from APPCTL_DESIRED"
[ "$(bao policy read workbricks-c1-audit | norm)" = "$AUDIT_DESIRED" ] || fail "policy workbricks-c1-audit differs from AUDIT_DESIRED"
[ "$(bao policy read workbricks-c1-secrets | norm)" = "$SECRETS_DESIRED" ] || fail "policy workbricks-c1-secrets differs from SECRETS_DESIRED"
[ "$(bao policy read workbricks-c1-image-signer | norm)" = "$IMAGE_DESIRED" ] || fail "policy workbricks-c1-image-signer differs from IMAGE_DESIRED"
[ "$(bao policy read workbricks-release-secrets | norm)" = "$RELSEC_DESIRED" ] || fail "policy workbricks-release-secrets differs from RELSEC_DESIRED"
[ "$(bao policy read workbricks-release-forge-store | norm)" = "$FSTORE_DESIRED" ] || fail "policy workbricks-release-forge-store differs from FSTORE_DESIRED"
role_is() { # role SA namespaces policy
  [ "$(field "$1" bound_service_account_names)" = "[$2]" ] || fail "role $1: SA"
  [ "$(field "$1" bound_service_account_namespaces)" = "[$3]" ] || fail "role $1: namespaces"
  [ "$(field "$1" token_policies)" = "[$4]" ] || fail "role $1: policy"
}
role_is workbricks-c1-gatekeeper gatekeeper workbricks-c1 workbricks-c1-gatekeeper
role_is workbricks-c1-app-control app-control workbricks-c1 workbricks-c1-app-control
role_is workbricks-c1-audit audit workbricks-c1 workbricks-c1-audit
role_is workbricks-c1-secrets secret-delivery "workbricks-c1 workbricks-c1-data" workbricks-c1-secrets
role_is workbricks-c1-image-signer workbricks-image-signer workbricks-release workbricks-c1-image-signer
role_is workbricks-release-secrets release-secrets workbricks-release workbricks-release-secrets
role_is workbricks-release-forge-store workbricks-release-forge-store openbao workbricks-release-forge-store
for r in workbricks-c1-gatekeeper workbricks-c1-app-control workbricks-c1-audit workbricks-c1-secrets \
  workbricks-c1-image-signer workbricks-release-secrets workbricks-release-forge-store; do
  if field "$r" bound_service_account_namespaces | grep -q sandbox; then fail "role $r reaches the sandbox namespace"; fi
done
# The workbricks-release roles' own shape (the cell roles keep theirs, checked in 3).
signer_shape() {
  [ "$(field workbricks-c1-image-signer audience)" = openbao-workbricks-image-signer ] || fail "image-signer: audience"
  for want in token_ttl=600 token_max_ttl=0 token_explicit_max_ttl=600 token_period=0 token_num_uses=13 \
    token_type=default token_no_default_policy=true; do
    [ "$(field workbricks-c1-image-signer "${want%%=*}")" = "${want#*=}" ] || fail "image-signer: ${want%%=*}"
  done
  [ -z "$(field workbricks-c1-image-signer bound_service_account_namespace_selector)" ] || fail "image-signer: selector"
  [ "$(field workbricks-c1-image-signer token_bound_cidrs)" = "[]" ] || fail "image-signer: CIDRs"
}
signer_shape
[ "$(field workbricks-release-secrets audience)" = openbao-workbricks-release-secrets ] || fail "release-secrets: audience"
[ "$(field workbricks-release-secrets token_ttl)" = 3600 ] || fail "release-secrets: token_ttl"
[ "$(field workbricks-release-secrets token_no_default_policy)" = false ] || fail "release-secrets: default policy"
# The forge store (C6): its audience, 5 minutes, four uses, no default policy.
[ "$(field workbricks-release-forge-store audience)" = openbao-workbricks-release-forge-store ] || fail "forge-store: audience"
for want in token_ttl=300 token_max_ttl=0 token_explicit_max_ttl=300 token_period=0 token_num_uses=4 \
  token_type=default token_no_default_policy=true; do
  [ "$(field workbricks-release-forge-store "${want%%=*}")" = "${want#*=}" ] || fail "forge-store: ${want%%=*}"
done
for r in workbricks-c1-gatekeeper workbricks-c1-app-control workbricks-c1-audit workbricks-c1-secrets; do
  [ -z "$(field "$r" audience 2>/dev/null)" ] || fail "cell role $r gained an audience"
done
if bao policy list | grep -qx workbricks-c1-signing; then fail "a fresh run wrote the retired policy"; fi
if bao list auth/kubernetes/role | grep -qx workbricks-c1-signing; then fail "a fresh run wrote the retired role"; fi
expect $N "retired role workbricks-c1-signing absent; nothing to delete"
expect $N "retired policy workbricks-c1-signing absent; nothing to delete"
# The image keys' public keys are logged as PEM between fixed markers, equal to the vault's.
pk_logged() { sed -n "/^--- public keys of $2 (PEM, public) ---\$/,/^--- end public keys of $2 ---\$/p" /tmp/run.$1 | grep -v '^--- ' | tr -d '\n'; }
pk_vault() { keyj "$1" | sed -n 's/^ *"public_key": "\(.*\)",\{0,1\}$/\1/p' | sed 's/\\n//g' | tr -d '\n'; }
for k in workbricks-c1-image workbricks-c1-image-standby; do
  got="$(pk_logged $N $k)"; want="$(pk_vault $k)"
  case "$got" in -----BEGIN\ PUBLIC\ KEY-----*-----END\ PUBLIC\ KEY-----) ;; *) cat /tmp/run.$N >&2; fail "no PEM logged for $k" ;; esac
  [ "$got" = "$want" ] || fail "the logged public key of $k differs from the vault's"
done
[ "$(pk_logged $N workbricks-c1-image)" != "$(pk_logged $N workbricks-c1-image-standby)" ] || fail "active and standby logged the same key"
if grep -q 'public keys of workbricks-c1-release' /tmp/run.$N; then fail "a non-image key's public key was logged"; fi
echo "1: first run -> transit/, 5 keys (p256, not exportable), 7 pinned policies, 7 roles (3 audience-bound), nothing retired"

# 2. second run keeps the keys
run || { cat /tmp/run.$N >&2; fail "second run"; }
expect $N "transit engine at transit/ present"
expect $N "policy workbricks-c1-app-control matches a reviewed form"
expect $N "policy workbricks-c1-audit matches a reviewed form"
for k in $KEYS; do keyj "$k" | grep -q '"latest_version": 1' || fail "a re-run changed key $k"; done
echo "2: re-run -> everything re-asserted, keys unchanged"

# 10. the registry copy. Runs 1 and 2 above: written once, then left alone.
copyv() { bao kv metadata get -mount=af -format=json workbricks/release/registry | sed -n 's/^ *"current_version": \([0-9]*\).*/\1/p'; }
copy() { bao kv get -mount=af -field="${1:-password}" workbricks/release/registry; }
expect 1 "registry copy af/workbricks/release/registry password: absent; written"
expect 2 "registry copy af/workbricks/release/registry password: equal to af/estate/registry workbricks_ci_password; unchanged"
[ "$(copy)" = "$WBCI_SEED" ] || fail "copy: not the source's value after the first run"
[ "$(copyv)" = 1 ] || fail "copy: an equal re-run rewrote it (version $(copyv))"
bao kv patch -mount=af workbricks/release/registry username=workbricks-ci >/dev/null
run || { cat /tmp/run.$N >&2; fail "run with an equal copy"; }
expect $N "password: equal to af/estate/registry workbricks_ci_password; unchanged"
[ "$(copyv)" = 2 ] || fail "copy: an equal run rewrote it (version $(copyv), want 2)"
printf '%s' "$WBCI_ROTATED" | bao kv patch -mount=af estate/registry workbricks_ci_password=- >/dev/null
run || { cat /tmp/run.$N >&2; fail "run after a rotation"; }
expect $N "password: differed from its source; rewritten"
[ "$(copy)" = "$WBCI_ROTATED" ] || fail "copy: did not follow the rotated source"
[ "$(copyv)" = 3 ] || fail "copy: version $(copyv) after the rotation, want 3"
[ "$(copy username)" = workbricks-ci ] || fail "copy: the rewrite dropped another field"
printf '%s' hand-set | bao kv patch -mount=af workbricks/release/registry password=- >/dev/null
run || { cat /tmp/run.$N >&2; fail "run over a hand-set copy"; }
expect $N "password: differed from its source; rewritten"
[ "$(copy)" = "$WBCI_ROTATED" ] || fail "copy: a hand-set value survived a run"
bao kv metadata delete -mount=af workbricks/release/registry >/dev/null
run || { cat /tmp/run.$N >&2; fail "run with the copy deleted"; }
expect $N "password: absent; written"
[ "$(copy)" = "$WBCI_ROTATED" ] || fail "copy: not re-created after a delete"
# A soft delete (`bao kv delete`) keeps the metadata: the run writes a new version, check-and-set on the
# deleted one, instead of patching a version that has no data.
v="$(copyv)"
bao kv delete -mount=af workbricks/release/registry >/dev/null
run || { cat /tmp/run.$N >&2; fail "run with the copy's current version soft-deleted"; }
expect $N "password: current version $v deleted or destroyed; written as a new version (kv put -cas=$v)"
[ "$(copy)" = "$WBCI_ROTATED" ] || fail "copy: not re-created after a soft delete"
[ "$(copyv)" = $((v + 1)) ] || fail "copy: version $(copyv) after a soft delete of version $v"
v="$(copyv)"
bao kv destroy -mount=af -versions="$v" workbricks/release/registry >/dev/null
run || { cat /tmp/run.$N >&2; fail "run with the copy's current version destroyed"; }
expect $N "password: current version $v deleted or destroyed; written as a new version (kv put -cas=$v)"
[ "$(copy)" = "$WBCI_ROTATED" ] || fail "copy: not re-created after a destroy"
[ "$(copyv)" = $((v + 1)) ] || fail "copy: version $(copyv) after destroying version $v"
# A metadata lookup that fails (here: denied to the Job's token) never selects a blind overwrite: the
# create is check-and-set 0, which the vault refuses over the existing document, and the Job fails
# with the document (and its other field) as it was.
bao kv patch -mount=af workbricks/release/registry username=workbricks-ci >/dev/null
printf '%s' hand-set | bao kv patch -mount=af workbricks/release/registry password=- >/dev/null
bao policy write t-no-copy-metadata - >/dev/null <<'HCL'
path "*" { capabilities = ["create", "read", "update", "patch", "delete", "list", "sudo"] }
path "af/metadata/workbricks/release/registry" { capabilities = ["deny"] }
HCL
NOMETA="$(bao token create -policy=t-no-copy-metadata -field=token)"
v="$(copyv)"
N=$((N + 1))
if BAO_TOKEN="$NOMETA" sh /w/provision.sh >/tmp/run.$N 2>&1; then cat /tmp/run.$N >&2; fail "a failed metadata lookup must fail the Job"; fi
expect $N "registry copy af/workbricks/release/registry (absent, version 0): the check-and-set write was refused"
if grep -q "provisioning complete" /tmp/run.$N; then fail "a run whose metadata lookup failed completed"; fi
[ "$(copyv)" = "$v" ] && [ "$(copy)" = hand-set ] && [ "$(copy username)" = workbricks-ci ] ||
  fail "copy: changed by a run whose metadata lookup failed"
run || { cat /tmp/run.$N >&2; fail "run after the failed metadata lookup"; }
expect $N "password: differed from its source; rewritten (kv patch -cas=$v)"
[ "$(copy)" = "$WBCI_ROTATED" ] && [ "$(copy username)" = workbricks-ci ] || fail "copy: the patch lost a field"
before="$(copyv)"
printf '%s' "$CI_SEED" | bao kv put -mount=af estate/registry ci_password=- >/dev/null
if run; then fail "a missing source field must fail the Job"; fi
expect $N "af/estate/registry field workbricks_ci_password cannot be read (absent?); the registry copy is not made; aborting"
if grep -q "provisioning complete" /tmp/run.$N; then fail "a run without the source field completed"; fi
[ "$(copy)" = "$WBCI_ROTATED" ] && [ "$(copyv)" = "$before" ] || fail "copy: changed by a run without the source"
printf '' | bao kv patch -mount=af estate/registry workbricks_ci_password=- >/dev/null
if run; then fail "an empty source field must fail the Job"; fi
expect $N "af/estate/registry field workbricks_ci_password is empty; the registry copy is not made; aborting"
[ "$(copy)" = "$WBCI_ROTATED" ] || fail "copy: changed by a run with an empty source"
if bao kv get -mount=af -format=json workbricks/release/registry | grep -q "$CI_SEED"; then fail "the global ci password reached the copy"; fi
no_value_printed() {
  i=1
  while [ "$i" -le "$N" ]; do
    for v in "$WBCI_SEED" "$WBCI_ROTATED" "$CI_SEED"; do
      if grep -q "$v" "/tmp/run.$i"; then fail "run $i printed a seeded registry password"; fi
    done
    i=$((i + 1))
  done
}
no_value_printed
# Put the source back for the scenarios below.
printf '%s' "$WBCI_ROTATED" | bao kv patch -mount=af estate/registry workbricks_ci_password=- >/dev/null
echo "10: registry copy -> written when absent, equal not rewritten (version kept, other fields kept), rotation followed, hand-set put back, soft-deleted/destroyed re-versioned, failed metadata lookup fails closed, missing/empty source fails, no value in any output"

# 3. drift on a ROLE (a role write keeps omitted fields) is cleared: the login-widening fields and
# the token fields alike.
bao write auth/kubernetes/role/workbricks-c1-secrets bound_service_account_namespace_selector='{"matchLabels":{"any":"ns"}}' audience=other token_bound_cidrs=10.0.0.0/8 \
  token_max_ttl=48h token_explicit_max_ttl=72h token_period=10m token_num_uses=3 token_type=service token_no_default_policy=true >/dev/null
[ -n "$(field workbricks-c1-secrets bound_service_account_namespace_selector)" ] || fail "test setup: selector not set"
[ "$(field workbricks-c1-secrets token_num_uses)" = 3 ] || fail "test setup: token_num_uses not set"
run || { cat /tmp/run.$N >&2; fail "run after role drift"; }
[ -z "$(field workbricks-c1-secrets bound_service_account_namespace_selector)" ] || fail "the namespace selector survived a run"
[ -z "$(field workbricks-c1-secrets audience 2>/dev/null)" ] || fail "the audience survived a run"
[ "$(field workbricks-c1-secrets token_bound_cidrs)" = "[]" ] || fail "token_bound_cidrs survived a run"
for want in token_ttl=3600 token_max_ttl=0 token_explicit_max_ttl=0 token_period=0 token_num_uses=0 token_type=default token_no_default_policy=false; do
  [ "$(field workbricks-c1-secrets "${want%%=*}")" = "${want#*=}" ] || fail "${want%%=*} drift survived a run"
done
echo "3: role drift (namespace selector, audience, CIDRs, token TTLs/period/uses/type/default policy) -> cleared"

# 3b. drift on the image-signer role: its audience dropped (any token could log in), longer TTLs,
# unlimited uses, the default policy back -> all reverted by the next run.
bao write auth/kubernetes/role/workbricks-c1-image-signer audience="" token_ttl=24h token_explicit_max_ttl=0 \
  token_num_uses=0 token_no_default_policy=false bound_service_account_namespace_selector='{"matchLabels":{"any":"ns"}}' >/dev/null
[ -z "$(field workbricks-c1-image-signer audience 2>/dev/null)" ] || fail "test setup: audience not dropped"
run || { cat /tmp/run.$N >&2; fail "run after image-signer drift"; }
signer_shape
echo "3b: image-signer drift (audience, TTLs, uses, default policy, selector) -> reverted"

# 4. least privilege. allow/deny run a command as a given token; deny fails the test if it works.
IN=aGVsbG8= # "hello"
allow() { msg=$1; t=$2; shift 2; env BAO_TOKEN="$t" "$@" >/dev/null 2>&1 || fail "$msg"; }
deny() { msg=$1; t=$2; shift 2; if env BAO_TOKEN="$t" "$@" >/dev/null 2>&1; then fail "$msg"; fi; }
GK="$(bao token create -policy=workbricks-c1-gatekeeper -field=token)"
AC="$(bao token create -policy=workbricks-c1-app-control -field=token)"
AU="$(bao token create -policy=workbricks-c1-audit -field=token)"
SC="$(bao token create -policy=workbricks-c1-secrets -field=token)"
IS="$(bao token create -policy=workbricks-c1-image-signer -no-default-policy -field=token)"
RS="$(bao token create -policy=workbricks-release-secrets -field=token)"
FS="$(bao token create -policy=workbricks-release-forge-store -no-default-policy -field=token)"
allow "gatekeeper cannot sign with jwks-root (jws)" "$GK" bao write transit/sign/workbricks-c1-jwks-root input=$IN marshaling_algorithm=jws
allow "gatekeeper cannot sign with jwks-root/sha2-256" "$GK" bao write transit/sign/workbricks-c1-jwks-root/sha2-256 input=$IN
allow "gatekeeper cannot read jwks-root's public keys" "$GK" bao read transit/keys/workbricks-c1-jwks-root
deny "gatekeeper signs with release" "$GK" bao write transit/sign/workbricks-c1-release input=$IN
deny "gatekeeper signs with sha2-512" "$GK" bao write transit/sign/workbricks-c1-jwks-root/sha2-512 input=$IN
allow "app-control cannot sign with release" "$AC" bao write transit/sign/workbricks-c1-release input=$IN
allow "app-control cannot sign with release/sha2-256" "$AC" bao write transit/sign/workbricks-c1-release/sha2-256 input=$IN
allow "app-control cannot read release's public keys" "$AC" bao read transit/keys/workbricks-c1-release
deny "app-control signs with audit" "$AC" bao write transit/sign/workbricks-c1-audit input=$IN
deny "app-control signs with jwks-root" "$AC" bao write transit/sign/workbricks-c1-jwks-root input=$IN
deny "app-control reads audit's keys" "$AC" bao read transit/keys/workbricks-c1-audit
allow "audit cannot sign with audit" "$AU" bao write transit/sign/workbricks-c1-audit input=$IN
allow "audit cannot sign with audit/sha2-256" "$AU" bao write transit/sign/workbricks-c1-audit/sha2-256 input=$IN
allow "audit cannot read audit's public keys" "$AU" bao read transit/keys/workbricks-c1-audit
deny "audit signs with release" "$AU" bao write transit/sign/workbricks-c1-release input=$IN
deny "audit signs with jwks-root" "$AU" bao write transit/sign/workbricks-c1-jwks-root input=$IN
deny "audit reads release's keys" "$AU" bao read transit/keys/workbricks-c1-release
allow "image-signer cannot sign with image/sha2-256" "$IS" bao write transit/sign/workbricks-c1-image/sha2-256 input=$IN
allow "image-signer cannot read image's public keys" "$IS" bao read transit/keys/workbricks-c1-image
allow "image-signer cannot read the standby's public keys" "$IS" bao read transit/keys/workbricks-c1-image-standby
deny "image-signer signs with the standby key" "$IS" bao write transit/sign/workbricks-c1-image-standby/sha2-256 input=$IN
deny "image-signer signs with the standby key (base path)" "$IS" bao write transit/sign/workbricks-c1-image-standby input=$IN
deny "image-signer signs on image's base path" "$IS" bao write transit/sign/workbricks-c1-image input=$IN
deny "image-signer signs with sha2-512" "$IS" bao write transit/sign/workbricks-c1-image/sha2-512 input=$IN
# A REAL signature (root signs), so the only reason the signer's verify can fail is the missing capability.
SIG=$(bao write -field=signature transit/sign/workbricks-c1-image/sha2-256 input=$IN)
[ "$(bao write -field=valid transit/verify/workbricks-c1-image/sha2-256 input=$IN signature="$SIG")" = true ] ||
  fail "control: root cannot verify a real signature"
deny "image-signer verifies" "$IS" bao write transit/verify/workbricks-c1-image/sha2-256 input=$IN signature="$SIG"
out=$(env BAO_TOKEN="$IS" bao write transit/verify/workbricks-c1-image/sha2-256 input=$IN signature="$SIG" 2>&1) || true
case "$out" in *"permission denied"*) ;; *) fail "image-signer verify fails for a reason other than permission: $out" ;; esac
for k in workbricks-c1-jwks-root workbricks-c1-release workbricks-c1-audit; do
  deny "image-signer signs with $k" "$IS" bao write "transit/sign/$k/sha2-256" input=$IN
  deny "image-signer reads $k's keys" "$IS" bao read "transit/keys/$k"
done
for t in "$GK" "$AC" "$AU" "$SC" "$RS" "$FS"; do
  for k in workbricks-c1-image workbricks-c1-image-standby; do
    deny "a non-signer policy signs with $k" "$t" bao write "transit/sign/$k/sha2-256" input=$IN
    deny "a non-signer policy reads $k" "$t" bao read "transit/keys/$k"
  done
done
for t in "$GK" "$AC" "$AU" "$SC" "$IS" "$RS" "$FS"; do
  for k in $KEYS; do
    deny "a cell policy exports $k" "$t" bao read "transit/export/signing-key/$k"
    deny "a cell policy backs up $k" "$t" bao read "transit/backup/$k"
    deny "a cell policy rotates $k" "$t" bao write -f "transit/keys/$k/rotate"
    deny "a cell policy reconfigures $k" "$t" bao write "transit/keys/$k/config" deletion_allowed=true
  done
  deny "a cell policy creates a key" "$t" bao write -f transit/keys/workbricks-c1-extra
done
printf '%s' v | bao kv put -mount=af workbricks/c1/probe value=- >/dev/null
printf '%s' v | bao kv put -mount=af workbricks/c2/probe value=- >/dev/null
printf '%s' v | bao kv put -mount=af estate/probe value=- >/dev/null
allow "secrets cannot read af/workbricks/c1/*" "$SC" bao kv get -mount=af workbricks/c1/probe
deny "secrets reads another cell's path" "$SC" bao kv get -mount=af workbricks/c2/probe
deny "secrets reads af/estate" "$SC" bao kv get -mount=af estate/probe
deny "secrets writes af/workbricks/c1/*" "$SC" bao kv put -mount=af workbricks/c1/probe value=x
deny "gatekeeper reads the cell's KV" "$GK" bao kv get -mount=af workbricks/c1/probe
deny "secrets signs" "$SC" bao write transit/sign/workbricks-c1-jwks-root input=$IN
for t in "$AC" "$AU"; do deny "a signing policy reads the cell's KV" "$t" bao kv get -mount=af workbricks/c1/probe; done
printf '%s' v | bao kv put -mount=af workbricks/release/probe value=- >/dev/null
allow "release-secrets cannot read af/workbricks/release/*" "$RS" bao kv get -mount=af workbricks/release/probe
deny "release-secrets reads the cell's KV" "$RS" bao kv get -mount=af workbricks/c1/probe
deny "release-secrets reads af/estate" "$RS" bao kv get -mount=af estate/probe
deny "release-secrets reads af/estate/registry (the copy's source)" "$RS" bao kv get -mount=af estate/registry
allow "release-secrets cannot read the registry copy" "$RS" bao kv get -mount=af workbricks/release/registry
deny "release-secrets writes af/workbricks/release/*" "$RS" bao kv put -mount=af workbricks/release/probe value=x
deny "release-secrets signs" "$RS" bao write transit/sign/workbricks-c1-image/sha2-256 input=$IN
deny "the cell's secrets policy reads af/workbricks/release/*" "$SC" bao kv get -mount=af workbricks/release/probe
for t in "$IS" "$GK" "$AC" "$AU"; do deny "a signing policy reads the release KV" "$t" bao kv get -mount=af workbricks/release/probe; done
deny "image-signer reads the cell's KV" "$IS" bao kv get -mount=af workbricks/c1/probe
# The forge store (C6): writes and reads af/workbricks/release/forge, that one document, and nothing else: no delete,
# no destroy, no metadata, no other path, no list.
allow "forge-store cannot write the forge document" "$FS" sh -c \
  'printf %s ftok-1 | bao kv put -mount=af workbricks/release/forge token=-'
[ "$(env BAO_TOKEN="$FS" bao kv get -mount=af -field=token workbricks/release/forge)" = ftok-1 ] ||
  fail "forge-store cannot read the forge document back"
allow "forge-store cannot write the forge document again (a rerun)" "$FS" sh -c \
  'printf %s ftok-2 | bao kv put -mount=af workbricks/release/forge token=-'
[ "$(bao kv get -mount=af -field=token workbricks/release/forge)" = ftok-2 ] || fail "forge-store's second write is not the live version"
deny "forge-store reads the forge document's metadata" "$FS" bao kv metadata get -mount=af workbricks/release/forge
deny "forge-store soft-deletes the forge document" "$FS" bao kv delete -mount=af workbricks/release/forge
deny "forge-store undeletes a forge version" "$FS" bao kv undelete -mount=af -versions=1 workbricks/release/forge
deny "forge-store destroys a forge version" "$FS" bao kv destroy -mount=af -versions=1 workbricks/release/forge
deny "forge-store deletes the forge metadata" "$FS" bao kv metadata delete -mount=af workbricks/release/forge
deny "forge-store changes the forge metadata" "$FS" bao kv metadata put -mount=af -max-versions=1 workbricks/release/forge
deny "forge-store reads the release prefix" "$FS" bao kv get -mount=af workbricks/release/probe
deny "forge-store reads the registry copy" "$FS" bao kv get -mount=af workbricks/release/registry
deny "forge-store reads another document's metadata" "$FS" bao kv metadata get -mount=af workbricks/release/registry
printf %s v | bao kv put -mount=af workbricks/release/forge2 token=- >/dev/null
bao kv get -mount=af workbricks/release/forge2 >/dev/null || fail "test setup: forge2 not written"
deny "forge-store reads a sibling that shares its prefix" "$FS" bao kv get -mount=af workbricks/release/forge2
deny "forge-store writes a sibling that shares its prefix" "$FS" sh -c \
  'printf %s x | bao kv put -mount=af workbricks/release/forge2 token=-'
deny "forge-store writes another release document" "$FS" sh -c \
  'printf %s x | bao kv put -mount=af workbricks/release/other token=-'
deny "forge-store reads the cell's KV" "$FS" bao kv get -mount=af workbricks/c1/probe
deny "forge-store reads af/estate/registry" "$FS" bao kv get -mount=af estate/registry
deny "forge-store lists the release prefix" "$FS" bao kv list -mount=af workbricks/release
deny "forge-store signs" "$FS" bao write transit/sign/workbricks-c1-image/sha2-256 input=$IN
deny "forge-store creates a token" "$FS" bao token create -policy=workbricks-release-forge-store
deny "forge-store looks itself up (no default policy)" "$FS" bao token lookup
allow "forge-store cannot revoke itself" "$FS" bao token revoke -self
deny "a revoked forge-store token still writes" "$FS" sh -c \
  'printf %s ftok-3 | bao kv put -mount=af workbricks/release/forge token=-'
[ "$(bao kv get -mount=af -field=token workbricks/release/forge)" = ftok-2 ] || fail "a revoked forge-store token wrote"
bao kv metadata delete -mount=af workbricks/release/forge >/dev/null
allow "image-signer cannot revoke itself" "$IS" bao token revoke -self
deny "a revoked image-signer token still signs" "$IS" bao write transit/sign/workbricks-c1-image/sha2-256 input=$IN
echo "4: least privilege -> own key only per role (image signer: active image key, sha2-256, no verify), public keys only, no export/backup/rotate/config, KV per prefix, forge store on its one document, revoke-self"

# 5. drifted policy -> refused before anything is rewritten
bao policy write workbricks-c1-secrets - >/dev/null <<'P'
path "af/data/workbricks/c1/*" { capabilities = ["read", "list"] }
P
bao write auth/kubernetes/role/workbricks-c1-secrets bound_service_account_names=marker bound_service_account_namespaces=workbricks-c1 token_policies=workbricks-c1-secrets >/dev/null
if run; then fail "a drifted policy must be refused"; fi
expect $N "REFUSING: policy workbricks-c1-secrets"
bao policy read workbricks-c1-secrets | grep -q '"list"' || fail "the drifted policy was rewritten anyway"
[ "$(field workbricks-c1-secrets bound_service_account_names)" = "[marker]" ] || fail "a role was rewritten after a refusal"
echo "5: drifted policy -> refused, nothing rewritten"

# 6. fresh vault, something else at transit/ -> refused, nothing written
fresh_vault
bao secrets enable -path=transit kv-v2 >/dev/null
if run; then fail "a non-transit engine at transit/ must be refused"; fi
expect $N "REFUSING: transit/ is mounted, but not as a transit engine"
if bao policy list | grep -q workbricks; then fail "a policy was written after the mount refusal"; fi
echo "6: non-transit engine at transit/ -> refused, nothing written"

# 7. fresh vault, a key pre-created exportable -> refused, no policy or role
fresh_vault
bao secrets enable -path=transit transit >/dev/null
bao write -f transit/keys/workbricks-c1-audit type=ecdsa-p256 exportable=true >/dev/null
if run; then fail "an exportable key must be refused"; fi
expect $N "REFUSING: transit key workbricks-c1-audit"
if bao policy list | grep -q workbricks; then fail "a policy was written after the key refusal"; fi
if bao list auth/kubernetes/role >/dev/null 2>&1; then fail "a role was written after the key refusal"; fi
echo "7: exportable key -> refused, no policy or role written"

# The state the PREVIOUS Job version left behind: policy workbricks-c1-signing exactly as it wrote
# it, and role workbricks-c1-signing bound to signing@workbricks-c1.
old_signing_state() {
  bao policy write workbricks-c1-signing - >/dev/null <<'P'
path "transit/sign/workbricks-c1-release" { capabilities = ["update"] }
path "transit/sign/workbricks-c1-release/sha2-256" { capabilities = ["update"] }
path "transit/verify/workbricks-c1-release" { capabilities = ["update"] }
path "transit/verify/workbricks-c1-release/sha2-256" { capabilities = ["update"] }
path "transit/keys/workbricks-c1-release" { capabilities = ["read"] }
path "transit/sign/workbricks-c1-audit" { capabilities = ["update"] }
path "transit/sign/workbricks-c1-audit/sha2-256" { capabilities = ["update"] }
path "transit/verify/workbricks-c1-audit" { capabilities = ["update"] }
path "transit/verify/workbricks-c1-audit/sha2-256" { capabilities = ["update"] }
path "transit/keys/workbricks-c1-audit" { capabilities = ["read"] }
P
  bao write auth/kubernetes/role/workbricks-c1-signing bound_service_account_names=signing \
    bound_service_account_namespaces=workbricks-c1 token_policies=workbricks-c1-signing token_ttl=1h \
    alias_name_source=serviceaccount_uid >/dev/null
}

# 8. fresh vault holding the old signing policy + role -> both retired, the split roles in place;
# a re-run is a no-op for the retirement.
fresh_vault
old_signing_state
[ "$(bao policy read workbricks-c1-signing | norm)" = "$RETIRED_SIGN_FORM" ] || fail "test setup: the old policy is not RETIRED_SIGN_FORM"
run || { cat /tmp/run.$N >&2; fail "run over the old signing state"; }
expect $N "retired policy workbricks-c1-signing matches its last reviewed form"
expect $N "retired role workbricks-c1-signing deleted"
expect $N "retired policy workbricks-c1-signing deleted"
r_line="$(grep -n "retired role workbricks-c1-signing deleted" /tmp/run.$N | cut -d: -f1)"
p_line="$(grep -n "retired policy workbricks-c1-signing deleted" /tmp/run.$N | cut -d: -f1)"
[ "$r_line" -lt "$p_line" ] || fail "the retired policy was deleted before the retired role"
if bao policy list | grep -qx workbricks-c1-signing; then fail "the retired policy survived"; fi
if bao list auth/kubernetes/role | grep -qx workbricks-c1-signing; then fail "the retired role survived"; fi
role_is workbricks-c1-app-control app-control workbricks-c1 workbricks-c1-app-control
role_is workbricks-c1-audit audit workbricks-c1 workbricks-c1-audit
run || { cat /tmp/run.$N >&2; fail "re-run after the retirement"; }
expect $N "retired role workbricks-c1-signing absent; nothing to delete"
expect $N "retired policy workbricks-c1-signing absent; nothing to delete"
echo "8: old signing policy + role -> deleted (role first), app-control + audit in place; re-run is a no-op"

# 9. fresh vault, the old signing policy changed by hand -> REFUSED before any write: nothing
# retired, nothing created.
fresh_vault
old_signing_state
bao policy write workbricks-c1-signing - >/dev/null <<'P'
path "transit/sign/workbricks-c1-release" { capabilities = ["update"] }
path "transit/keys/workbricks-c1-release" { capabilities = ["read", "update"] }
P
if run; then fail "a drifted retired policy must be refused"; fi
expect $N "REFUSING: retired policy workbricks-c1-signing"
bao policy read workbricks-c1-signing | grep -q 'transit/keys/workbricks-c1-release" { capabilities = \["read", "update"\] }' ||
  fail "the drifted retired policy was changed or deleted"
bao list auth/kubernetes/role | grep -qx workbricks-c1-signing || fail "the retired role was deleted after a refusal"
if bao policy list | grep -qx workbricks-c1-app-control; then fail "a policy was written after the refusal"; fi
if bao secrets list | grep -q '^transit/'; then fail "transit/ was enabled after the refusal"; fi
echo "9: drifted retired policy -> refused before any write"
no_value_printed
echo "driver: all scenarios passed"
DRIVER

HOSTWORK="$WORK"
if command -v cygpath >/dev/null 2>&1; then HOSTWORK="$(cygpath -m "$WORK")"; export MSYS_NO_PATHCONV=1; fi
chmod 755 "$WORK"; chmod 644 "$WORK/provision.sh" "$WORK/driver.sh"
docker run --rm -u 100:1000 -v "$HOSTWORK:/w:ro" -e HOME=/tmp --entrypoint sh "$IMAGE" /w/driver.sh
echo "test-workbricks-c1-provision: OK (create, keep, registry copy, role drift, image-signer drift, least privilege, policy drift, foreign mount, exportable key, signing retirement, drifted retirement)"
