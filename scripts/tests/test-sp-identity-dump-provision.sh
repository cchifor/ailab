#!/bin/bash
# Integration test of the script that makes the transit key of hosted SpecPulse's identity dumps and its two roles
# (kubernetes/apps/infrastructure/security/openbao/sp-identity-dump-provision-job.yaml) under the Job's OWN image,
# against a REAL `bao server -dev` in the container, as test-relay-image-signing-provision.sh:
#   1. without transit/, or with another engine there: refused, nothing written.
#   2. first run: the key and its settings, two policies, two roles.
#   3. second run: the key is the same one (its creation time and version, and an old ciphertext still opens).
#   4. each policy does its one thing: no other operation, no other key, no reading of the key, no export.
#   5. a selector, an audience, CIDRs and a longer life added to a role by hand are cleared.
#   6. a policy changed by hand: refused before anything is rewritten.
#   7. a plain rotation: passes, and an old ciphertext still opens.
#   8. a raised min_decryption_version (2, and 10, which must not pass for 1), then a trim: refused, nothing changed.
#   9. an exportable key under this name: refused.
#   A role life of 18000 s must not pass for 1800 s either: the unit test runs the script's own comparison.
# Requires docker.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MANIFEST="$REPO_ROOT/kubernetes/apps/infrastructure/security/openbao/sp-identity-dump-provision-job.yaml"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
IMAGE="$(sed -n 's/^ *image: *\(quay.io\/openbao\/openbao:[^ ]*\).*/\1/p' "$MANIFEST" | head -1)"
[ -n "$IMAGE" ] || { echo "cannot find the Job image in $MANIFEST" >&2; exit 1; }

# The script is the ConfigMap's one block scalar, indented by four.
sed -n '/^  provision\.sh: |$/,/^---$/p' "$MANIFEST" | sed '1d;$d; s/^    //' > "$WORK/provision.sh"
grep -q '^set -eu$' "$WORK/provision.sh" || { echo "cannot extract provision.sh from $MANIFEST" >&2; exit 1; }

cat > "$WORK/driver.sh" <<'DRIVER'
set -eu
fail() { echo "FAIL: $*" >&2; exit 1; }
bao server -dev -dev-root-token-id=root -dev-listen-address=127.0.0.1:8200 >/tmp/server.log 2>&1 &
export BAO_ADDR=http://127.0.0.1:8200 BAO_TOKEN=root
i=0
until bao status >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 50 ] || fail "dev server did not start"; sleep 0.2; done
bao auth enable kubernetes >/dev/null
KEY=sp-identity-dump
N=0
run() { N=$((N + 1)); sh /w/provision.sh >/tmp/run.$N 2>&1; }
ok() { run || { cat /tmp/run.$N >&2; fail "run $N"; }; }
expect() { grep -q "$1" /tmp/run.$N || { cat /tmp/run.$N >&2; fail "run $N: expected '$1'"; }; }
clean() { if bao policy list | grep -q $KEY; then fail "a policy was written"; fi; }

if run; then fail "ran without transit/"; fi
expect "transit/ is absent"; clean
bao secrets enable -path=transit kv >/dev/null
if run; then fail "ran on another engine"; fi
expect "not a transit engine"; clean
bao secrets disable transit >/dev/null; bao secrets enable transit >/dev/null
echo "1: no transit engine -> refused, nothing written"

ok
for op in encrypt:sp-identity-pg-dump decrypt:sp-identity-pg-open; do
  r="$(bao read -format=json auth/kubernetes/role/$KEY-${op%%:*} | tr -d ' \n')"
  for want in "\"bound_service_account_names\":[\"${op#*:}\"]" "\"token_policies\":[\"$KEY-${op%%:*}\"]" \
    '"bound_service_account_namespaces":["specpulse-hosted"]' '"token_type":"batch"'; do
    echo "$r" | grep -qF "$want" || fail "role $op lacks $want"
  done
done
bao read -format=json transit/keys/$KEY | grep -q '"exportable": false' || fail "the key is exportable"
echo "2: first run -> key, two policies, two roles"

BEFORE="$(bao read -format=json transit/keys/$KEY | grep -A3 '"keys"')"
CT="$(bao write -field=ciphertext transit/encrypt/$KEY plaintext=eA==)"
ok
[ "$(bao read -format=json transit/keys/$KEY | grep -A3 '"keys"')" = "$BEFORE" ] || fail "a second run changed the key"
[ "$(bao write -field=plaintext transit/decrypt/$KEY ciphertext="$CT")" = "eA==" ] || fail "an old ciphertext is lost"
echo "3: second run -> the same key"

bao write -f transit/keys/other >/dev/null
OTHER="$(bao write -field=ciphertext transit/encrypt/other plaintext=eA==)"
token() { bao token create -policy=$KEY-$1 -no-default-policy -type=batch -ttl=5m -field=token; }
E="$(token encrypt)" D="$(token decrypt)"
BAO_TOKEN="$E" bao write transit/encrypt/$KEY plaintext=eA== >/dev/null || fail "encrypt role cannot encrypt"
BAO_TOKEN="$D" bao write transit/decrypt/$KEY ciphertext="$CT" >/dev/null || fail "decrypt role cannot decrypt"
denied() { if BAO_TOKEN="$1" bao "$2" "$3" ${4:-} >/tmp/d 2>&1; then fail "$2 $3 is allowed"; fi
  grep -q 'permission denied' /tmp/d || { cat /tmp/d >&2; fail "$2 $3 failed for another reason"; }; }
denied "$E" write transit/decrypt/$KEY "ciphertext=$CT"
denied "$D" write transit/encrypt/$KEY plaintext=eA==
denied "$E" write transit/encrypt/other plaintext=eA==
denied "$D" write transit/decrypt/other "ciphertext=$OTHER"
for t in "$E" "$D"; do
  denied "$t" read transit/keys/$KEY
  denied "$t" read transit/export/encryption-key/$KEY
  denied "$t" write transit/rewrap/$KEY "ciphertext=$CT"
  denied "$t" write transit/datakey/plaintext/$KEY bits=256
done
echo "4: one role encrypts only, the other decrypts only"

ROLE=auth/kubernetes/role/$KEY-decrypt
bao write $ROLE bound_service_account_namespace_selector='{"matchLabels":{"any":"ns"}}' audience=other \
  token_bound_cidrs=10.0.0.0/8 token_ttl=9h token_max_ttl=9h >/dev/null
ok
[ -z "$(bao read -field=bound_service_account_namespace_selector $ROLE)" ] || fail "the selector survived"
[ -z "$(bao read -field=audience $ROLE 2>/dev/null)" ] || fail "the audience survived"
[ "$(bao read -field=token_bound_cidrs $ROLE)" = "[]" ] || fail "the CIDRs survived"
[ "$(bao read -field=token_ttl $ROLE)" = 1800 ] || fail "the longer life survived"
echo "5: role drift -> cleared"

echo 'path "transit/+/sp-identity-dump" { capabilities = ["update"] }' | bao policy write $KEY-decrypt - >/dev/null
bao write auth/kubernetes/role/$KEY-encrypt token_ttl=1m >/dev/null
if run; then fail "a drifted policy must be refused"; fi
expect REFUSING
bao policy read $KEY-decrypt | grep -qF 'transit/+/' || fail "the drifted policy was rewritten"
[ "$(bao read -field=token_ttl auth/kubernetes/role/$KEY-encrypt)" = 60 ] || fail "a role was written after the refusal"
echo "6: drifted policy -> refused, nothing rewritten"

bao policy delete $KEY-decrypt >/dev/null
bao write -f transit/keys/$KEY/rotate >/dev/null
ok
[ "$(bao read -field=latest_version transit/keys/$KEY)" = 2 ] || fail "the key was not rotated"
[ "$(bao write -field=plaintext transit/decrypt/$KEY ciphertext="$CT")" = "eA==" ] || fail "an old ciphertext is lost"
echo "7: plain rotation -> passes"

# Refused with this message, and neither the key nor a role nor a policy is written (a role life of 60 s stays, and
# the policy deleted here stays away).
bao write auth/kubernetes/role/$KEY-encrypt token_ttl=1m >/dev/null
bao policy delete $KEY-decrypt >/dev/null
refused() {
  key_before="$(bao read -format=json -field=data transit/keys/$KEY)"
  if run; then fail "must be refused: $1"; fi
  expect "REFUSING: .*it has $1: nothing changed"
  [ "$(bao read -format=json -field=data transit/keys/$KEY)" = "$key_before" ] || fail "the key was changed: $1"
  [ "$(bao read -field=token_ttl auth/kubernetes/role/$KEY-encrypt)" = 60 ] || fail "a role was written: $1"
  if bao policy list | grep -q "$KEY-decrypt"; then fail "a policy was written: $1"; fi
}
bao write transit/keys/$KEY/config min_decryption_version=2 >/dev/null
refused '"min_decryption_version":2'
i=2; while [ $i -lt 10 ]; do i=$((i + 1)); bao write -f transit/keys/$KEY/rotate >/dev/null; done
bao write transit/keys/$KEY/config min_decryption_version=10 min_encryption_version=10 >/dev/null
refused '"min_decryption_version":10'
bao write transit/keys/$KEY/trim min_available_version=2 >/dev/null
bao write transit/keys/$KEY/config min_decryption_version=2 >/dev/null
refused '"min_decryption_version":2'
echo "8: raised minimum, trimmed key -> refused, nothing changed"

bao delete transit/keys/$KEY >/dev/null 2>&1 && fail "the key could be deleted"
bao write transit/keys/$KEY/config exportable=true >/dev/null
refused '"exportable":true'
echo "9: exportable key -> refused"
echo "driver: all scenarios passed"
DRIVER
chmod -R a+rX "$WORK"
docker run --rm --network none -u 100:1000 -e HOME=/tmp -v "$WORK:/w:ro" --entrypoint sh "$IMAGE" /w/driver.sh
