#!/bin/bash
# Integration test of the OpenBao provision script for Relay release image signing
# (kubernetes/apps/infrastructure/security/openbao/relay-image-signing-provision-job.yaml) under the
# Job's OWN image, against a REAL `bao server -dev` started inside the container -- no fake CLI:
#   0. no transit engine (workbricks-c1-provision-job.yaml owns it), or another engine at transit/:
#      REFUSED before the policy, the role or a key is written.
#   0b. a key that already exists exportable: REFUSED, and neither the policy nor the role is written.
#   1. first run: both keys ecdsa-p256 / not exportable / no plaintext backup / deletion not allowed,
#      the policy (exact grants), the token role, NO KV document and NO token minted.
#   2. second run: everything re-asserted; the keys are unchanged (same public keys).
#   3. a token minted from the role, exactly as the runbook mints it: orphan, not renewable, the
#      signer policy only (no default), capped at 30 minutes even when asked for more. It signs a
#      prehashed SHA-256 digest with the ACTIVE key on the sha2-256 path (cosign's hashivault call)
#      and reads both public keys; it is denied everything else: the unsuffixed sign path, another
#      hash, the standby key, verify, export, backup, rotate, config, trim, key creation, key list,
#      KV, token creation, policy reads and lookup-self. revoke-self ends it.
#   4. token-role drift (another policy, a glob, renewal, a period, a longer TTL, uses, CIDRs, the
#      default policy) is cleared by the next run.
#   5. a policy changed by hand: REFUSED before the policy or the role is rewritten.
# Requires docker. Exit non-zero on the first broken expectation.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MANIFEST="$REPO_ROOT/kubernetes/apps/infrastructure/security/openbao/relay-image-signing-provision-job.yaml"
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
bao server -dev -dev-root-token-id=root -dev-listen-address=127.0.0.1:8200 >/tmp/server.log 2>&1 &
export BAO_ADDR=http://127.0.0.1:8200 BAO_TOKEN=root
i=0; until bao status >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 50 ] || fail "dev server did not start"; sleep 0.2; done
bao secrets enable -path=af kv-v2 >/dev/null
bao kv put -mount=af estate/registry ci_password=marker >/dev/null
ACTIVE=relay-image-signing
STANDBY=relay-image-signing-standby
POLICY=relay-image-signer
TROLE=auth/token/roles/$POLICY
# 32 zero bytes, base64: a prehashed SHA-256-sized input, as cosign sends it.
DIGEST=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=
N=0
run() { N=$((N + 1)); sh /w/provision.sh >/tmp/run.$N 2>&1; }
expect() { grep -q "$2" /tmp/run.$1 || { cat /tmp/run.$1 >&2; fail "run $1: expected '$2'"; }; }
accessors() { bao list -format=json auth/token/accessors | tr -d '[] \n' | tr ',' '\n' | grep -c . ; }
nothing_written() { # <scenario>
  if bao policy list | grep -qx $POLICY; then fail "$1: a refused run wrote the policy"; fi
  if bao read $TROLE >/dev/null 2>&1; then fail "$1: a refused run wrote the token role"; fi
}
check_keys() {
  for k in $ACTIVE $STANDBY; do
    j="$(bao read -format=json transit/keys/$k | tr -d '[:space:]')"
    for want in '"type":"ecdsa-p256"' '"exportable":false' '"allow_plaintext_backup":false' '"deletion_allowed":false'; do
      echo "$j" | grep -q "$want" || fail "key $k: want $want in $j"
    done
  done
}
check_policy() {
  [ "$(bao policy read $POLICY | grep -c 'path ')" = 4 ] || fail "policy carries other than four paths"
  bao policy read $POLICY | grep -qF 'path "transit/sign/relay-image-signing/sha2-256" { capabilities = ["update"] }' || fail "sign grant"
  bao policy read $POLICY | grep -qF 'path "transit/keys/relay-image-signing" { capabilities = ["read"] }' || fail "active key read grant"
  bao policy read $POLICY | grep -qF 'path "transit/keys/relay-image-signing-standby" { capabilities = ["read"] }' || fail "standby key read grant"
  bao policy read $POLICY | grep -qF 'path "auth/token/revoke-self" { capabilities = ["update"] }' || fail "revoke-self grant"
}
check_token_role() {
  j="$(bao read -format=json $TROLE | tr -d '[:space:]')"
  for want in '"allowed_policies":\["relay-image-signer"\]' '"allowed_policies_glob":\[\]' '"disallowed_policies":\[\]' \
              '"disallowed_policies_glob":\[\]' '"allowed_entity_aliases":\[\]' '"orphan":true' '"renewable":false' \
              '"token_no_default_policy":true' '"token_explicit_max_ttl":1800[,}]' '"token_period":0[,}]' \
              '"period":0[,}]' '"explicit_max_ttl":0[,}]' '"token_type":"service"'; do
    echo "$j" | grep -q "$want" || fail "token role: want $want in $j"
  done
  if echo "$j" | grep -q '"token_num_uses":[1-9]\|"token_bound_cidrs":\["'; then fail "token role kept uses/CIDRs: $j"; fi
}
pubkeys() { bao read -format=json transit/keys/$ACTIVE | grep public_key; bao read -format=json transit/keys/$STANDBY | grep public_key; }

# 0. no transit engine -> refused before anything is written
if run; then fail "a run without the transit engine must be refused"; fi
expect $N "the transit/ engine is absent"
nothing_written 0
if bao secrets list | grep -q '^transit/'; then fail "a refused run enabled transit/"; fi
bao secrets enable -path=transit kv >/dev/null
if run; then fail "a run with another engine at transit/ must be refused"; fi
expect $N "REFUSING: transit/ is mounted, but not as a transit engine"
nothing_written 0
bao secrets disable transit >/dev/null
bao secrets enable transit >/dev/null
echo "0: no transit engine, or another engine at transit/ -> refused, nothing written"

# 0b. an exportable key -> refused; neither the policy nor the role is written
bao write -f transit/keys/$STANDBY type=ecdsa-p256 exportable=true >/dev/null
if run; then fail "an exportable standby key must be refused"; fi
expect $N "REFUSING: transit key $STANDBY exists with settings other than"
nothing_written 0b
bao write transit/keys/$STANDBY/config deletion_allowed=true >/dev/null
bao delete transit/keys/$STANDBY >/dev/null
echo "0b: an exportable key -> refused, policy and role not written"

# 1. first run
before_tokens="$(accessors)"
run || { cat /tmp/run.$N >&2; fail "first run"; }
expect $N "policy $POLICY absent"
expect $N "no KV document and no token written"
check_keys
check_policy
check_token_role
[ "$(accessors)" = "$before_tokens" ] || fail "the first run minted a token"
[ "$(bao kv list -mount=af -format=json estate | tr -d '[:space:]')" = '["registry"]' ] || fail "the run wrote KV"
echo "1: keys, policy and token role created; no KV, no token"

# 2. second run: idempotent, keys unchanged
keys_before="$(pubkeys)"
run || { cat /tmp/run.$N >&2; fail "second run"; }
expect $N "policy $POLICY matches a reviewed form"
check_keys
check_policy
check_token_role
[ "$(pubkeys)" = "$keys_before" ] || fail "the second run changed a key"
echo "2: second run re-asserts everything; keys unchanged"

# 3. a minted signing token: shape and least privilege
tok_json="$(bao write -format=json auth/token/create/$POLICY ttl=2h)"
T="$(echo "$tok_json" | sed -n 's/.*"client_token": "\([^"]*\)".*/\1/p' | head -1)"
A="$(echo "$tok_json" | sed -n 's/.*"accessor": "\([^"]*\)".*/\1/p' | head -1)"
[ -n "$T" ] && [ -n "$A" ] || fail "no token minted from the role: $tok_json"
look="$(bao token lookup -format=json -accessor "$A" | tr -d '[:space:]')"
echo "$look" | grep -q '"orphan":true' || fail "minted token is not an orphan: $look"
echo "$look" | grep -q '"renewable":false' || fail "minted token is renewable: $look"
echo "$look" | grep -q '"policies":\["relay-image-signer"\]' || fail "minted token carries other policies: $look"
ttl="$(echo "$look" | sed -n 's/.*"ttl":\([0-9]*\).*/\1/p')"
[ -n "$ttl" ] && [ "$ttl" -le 1800 ] && [ "$ttl" -gt 1700 ] || fail "minted token TTL $ttl is not capped at 30m"
as() { BAO_TOKEN="$T" "$@"; }
denied() { # <description> <command...> -- must fail with OpenBao's 403 "permission denied", not any error
  d="$1"; shift
  if BAO_TOKEN="$T" "$@" >/tmp/denied.out 2>&1; then cat /tmp/denied.out >&2; fail "the signing token was allowed to $d"; fi
  grep -q 'Code: 403' /tmp/denied.out && grep -q 'permission denied' /tmp/denied.out || {
    cat /tmp/denied.out >&2; fail "$d failed, but not with a 403 permission denied (a typo or a missing path would pass otherwise)"; }
}
sig="$(as bao write -field=signature transit/sign/$ACTIVE/sha2-256 input=$DIGEST prehashed=true)" || fail "sign on the sha2-256 path"
case "$sig" in vault:v1:*) ;; *) fail "unexpected signature form: $sig" ;; esac
as bao read -field=keys transit/keys/$ACTIVE | grep -q public_key || fail "read the active public key"
as bao read -field=keys transit/keys/$STANDBY | grep -q public_key || fail "read the standby public key"
denied "sign on the unsuffixed path" bao write transit/sign/$ACTIVE input=$DIGEST prehashed=true
denied "sign with sha2-512" bao write transit/sign/$ACTIVE/sha2-512 input=$DIGEST prehashed=true
denied "sign with the standby key" bao write transit/sign/$STANDBY/sha2-256 input=$DIGEST prehashed=true
denied "verify" bao write transit/verify/$ACTIVE/sha2-256 input=$DIGEST prehashed=true signature="$sig"
denied "export the key" bao read transit/export/signing-key/$ACTIVE
denied "back up the key" bao read transit/backup/$ACTIVE
denied "rotate the key" bao write -f transit/keys/$ACTIVE/rotate
denied "configure the key" bao write transit/keys/$ACTIVE/config deletion_allowed=true
denied "trim the key" bao write transit/keys/$ACTIVE/trim min_available_version=1
denied "create a key" bao write -f transit/keys/rogue type=ecdsa-p256
denied "list keys" bao list transit/keys
# A raw read: `bao kv get` answers a denied token with a preflight error, not the path's own 403.
denied "read KV" bao read af/data/estate/registry
denied "create a token" bao token create -policy=$POLICY
denied "create an orphan token" bao write -f auth/token/create-orphan
denied "mint from the role" bao write -f auth/token/create/$POLICY
denied "read a policy" bao policy read $POLICY
denied "look itself up" bao token lookup
as bao token revoke -self >/dev/null || fail "revoke-self"
if bao token lookup -accessor "$A" >/dev/null 2>&1; then fail "the token survived revoke-self"; fi
echo "3: minted token: orphan, non-renewable, signer policy only, capped at 30m; signs and reads, nothing else; revokes itself"

# 4. token-role drift is cleared by the next run
bao write $TROLE allowed_policies="$POLICY,default" allowed_policies_glob="relay-*" renewable=true orphan=false \
  token_period=1h token_explicit_max_ttl=24h token_num_uses=5 token_bound_cidrs=10.0.0.0/8 token_no_default_policy=false >/dev/null
run || { cat /tmp/run.$N >&2; fail "drift run"; }
check_token_role
echo "4: token-role drift (policies, glob, renewal, orphan, period, TTL, uses, CIDRs, default) -> cleared"

# 5. a drifted policy -> refused before the policy or the role is rewritten
bao policy write $POLICY - >/dev/null <<P
path "transit/sign/relay-image-signing/sha2-256" { capabilities = ["update"] }
path "transit/sign/relay-image-signing-standby/sha2-256" { capabilities = ["update"] }
path "transit/keys/relay-image-signing" { capabilities = ["read"] }
path "transit/keys/relay-image-signing-standby" { capabilities = ["read"] }
path "auth/token/revoke-self" { capabilities = ["update"] }
P
bao write $TROLE token_explicit_max_ttl=24h >/dev/null
if run; then fail "a drifted policy must be refused"; fi
expect $N "REFUSING: policy $POLICY"
bao policy read $POLICY | grep -q "$STANDBY/sha2-256" || fail "the drifted policy was rewritten anyway"
bao read -format=json $TROLE | tr -d '[:space:]' | grep -q '"token_explicit_max_ttl":86400' || fail "the token role was rewritten after a refusal"
echo "5: drifted policy -> refused, nothing rewritten"
echo "driver: all scenarios passed"
DRIVER

HOSTWORK="$WORK"
if command -v cygpath >/dev/null 2>&1; then HOSTWORK="$(cygpath -m "$WORK")"; export MSYS_NO_PATHCONV=1; fi
chmod 755 "$WORK"; chmod 644 "$WORK/provision.sh" "$WORK/driver.sh"
docker run --rm -u 100:1000 -v "$HOSTWORK:/w:ro" -e HOME=/tmp --entrypoint sh "$IMAGE" /w/driver.sh
echo "test-relay-image-signing-provision: OK (transit mount guard, exportable-key refusal, create, no KV, no token, signing-token least privilege, token-role drift, policy drift refusal)"
