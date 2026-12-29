#!/bin/bash
# Integration test of the script that makes the workstation's scoped UniFi key reader
# (kubernetes/apps/infrastructure/security/openbao/home-net-unifi-provision-job.yaml) under the Job's OWN image,
# against a REAL `bao server -dev` in the container, as test-sp-identity-dump-provision.sh. Synthetic values only.
#   1. first run: both policies and the role, every field as written; the second run: "matches a reviewed form"
#      for each policy.
#   2. the login, through a stand-in for the kube-apiserver's TokenReview (review.sh at 127.0.0.1:8443) that vouches
#      for whatever identity a token claims, so every refusal below is OpenBao's own:
#        - the runbook's own pipeline (jwt=- on stdin) gives a 15-minute batch token with home-net-unifi-read and
#          home-net-unifi-guest-wifi alone, not renewable, for home-net-unifi@openbao-clients, and reads the key;
#        - another ServiceAccount, another namespace, the API server's audience or another OpenBao role's audience:
#          refused.
#   3. least privilege of the login's own token. On af/data/estate/unifi: read only; no metadata, no list, no write (a
#      well-formed check-and-set write too: a malformed one fails on its input before the policy is asked), no
#      delete, no other estate path, no sys/, no token lookup or creation, no raft snapshot. The two probes of
#      `unifi_key.py check` that are not reads, with its own bodies: refused (403); and with the policy drifted to
#      allow both, refused before OpenBao acts (400): a batch token creates no token, and the write's check-and-set
#      version matches no document, the document removed between the check's read and its write included (where
#      a cas=0 write, the probe before, creates it). Nothing is minted or written; the policy is then put back.
#      On af/data/estate/unifi-guest-wifi: read, and a check-and-set update of the document that exists (a stale one
#      refused by OpenBao); no create of it once it is gone, no other path, no patch, delete, destroy, undelete,
#      metadata read, write or delete.
#   4. a role changed by hand (another ServiceAccount, a namespace selector, another audience, CIDRs, the default
#      policy, a service token, 4 hours): cleared by the next run.
#   5. the read policy changed by hand: refused, neither it nor the role rewritten. 5b. the guest policy changed by
#      hand (an extra capability, an extra path, a glob): refused before the read policy or the role is rewritten
#      (the read policy carries a comment a rewrite would drop).
#   No value appears in the Job's output.
# Requires docker.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MANIFEST="$REPO_ROOT/kubernetes/apps/infrastructure/security/openbao/home-net-unifi-provision-job.yaml"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
IMAGE="$(sed -n 's/^ *image: *\(quay.io\/openbao\/openbao:[^ ]*\).*/\1/p' "$MANIFEST" | head -1)"
[ -n "$IMAGE" ] || { echo "cannot find the Job image in $MANIFEST" >&2; exit 1; }

# The script is the ConfigMap's one block scalar, indented by four.
sed -n '/^  provision\.sh: |$/,/^---$/p' "$MANIFEST" | sed '1d;$d; s/^    //' > "$WORK/provision.sh"
grep -q '^set -eu$' "$WORK/provision.sh" || { echo "cannot extract provision.sh from $MANIFEST" >&2; exit 1; }
# The auth method wants a CA beside a configured host; the stand-in speaks plain HTTP, so any public CA does.
cp "$REPO_ROOT/ansible/roles/openbao_agent/files/ailab-root-ca.crt" "$WORK/ca.crt"

# One connection of the stand-in TokenReview (busybox nc -lk -e). It answers 201 with the token's own `sub` and uid
# and the audiences it was asked about; it checks nothing, on purpose.
cat > "$WORK/review.sh" <<'REVIEW'
len=0
while IFS= read -r line; do
  line="$(printf '%s' "$line" | tr -d '\r')"
  [ -n "$line" ] || break
  case "$line" in [Cc]ontent-[Ll]ength:*) len="$(printf '%s' "${line#*:}" | tr -dc '0-9')" ;; esac
done
body="$(head -c "${len:-0}")"
echo "review" >> /tmp/reviews.log
token="$(printf '%s' "$body" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')"
auds="$(printf '%s' "$body" | sed -n 's/.*"audiences":\(\[[^]]*\]\).*/\1/p')"
p="$(printf '%s' "$token" | cut -d. -f2 | tr '_-' '/+')"
while [ $(( ${#p} % 4 )) -ne 0 ]; do p="$p="; done
claims="$(printf '%s' "$p" | base64 -d 2>/dev/null || true)"
sub="$(printf '%s' "$claims" | sed -n 's/.*"sub":"\([^"]*\)".*/\1/p')"
uid="$(printf '%s' "$claims" | sed -n 's/.*"uid":"\([^"]*\)".*/\1/p')"
resp="$(printf '{"kind":"TokenReview","apiVersion":"authentication.k8s.io/v1","status":{"authenticated":true,"user":{"username":"%s","uid":"%s","groups":["system:serviceaccounts"]},"audiences":%s}}' "$sub" "$uid" "${auds:-[]}")"
printf 'HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s' "${#resp}" "$resp"
REVIEW

cat > "$WORK/driver.sh" <<'DRIVER'
set -eu
fail() { echo "FAIL: $*" >&2; exit 1; }
bao server -dev -dev-root-token-id=root -dev-listen-address=127.0.0.1:8200 >/tmp/server.log 2>&1 &
nc -lk -s 127.0.0.1 -p 8443 -e sh /w/review.sh >/tmp/review.err 2>&1 &
export BAO_ADDR=http://127.0.0.1:8200 BAO_TOKEN=root
i=0
until bao status >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 50 ] || fail "dev server did not start"; sleep 0.2; done
bao secrets enable -path=af kv-v2 >/dev/null
bao auth enable kubernetes >/dev/null
bao write auth/kubernetes/config kubernetes_host=http://127.0.0.1:8443 kubernetes_ca_cert=@/w/ca.crt \
  disable_local_ca_jwt=true >/dev/null
R=auth/kubernetes/role/home-net-unifi
BOTH='"token_policies":["home-net-unifi-guest-wifi","home-net-unifi-read"]'
N=0
run() { N=$((N + 1)); sh /w/provision.sh >/tmp/run.$N 2>&1; }
ok() { run || { cat /tmp/run.$N >&2; fail "run $N"; }; }
expect() { grep -q "$1" /tmp/run.$N || { cat /tmp/run.$N >&2; fail "run $N: expected '$1'"; }; }
field() { bao read -format=json "$R" | tr -d '[:space:]'; }

ok
expect "policy home-net-unifi-read absent"
expect "policy home-net-unifi-guest-wifi absent"
expect "role home-net-unifi written: home-net-unifi@openbao-clients, audience openbao-home-net-unifi"
norm() { bao policy read "$1" | sed -e 's/^[[:space:]]*#.*$//' | tr -d '[:space:]'; }
READ_FORM='path"af/data/estate/unifi"{capabilities=["read"]}'
WIFI_FORM='path"af/data/estate/unifi-guest-wifi"{capabilities=["read","update"]}'
[ "$(norm home-net-unifi-read)" = "$READ_FORM" ] || fail "the read policy is not the one read"
[ "$(norm home-net-unifi-guest-wifi)" = "$WIFI_FORM" ] || fail "the guest Wi-Fi policy is not read and update"
rj="$(field)"
for want in '"bound_service_account_names":["home-net-unifi"]' '"bound_service_account_namespaces":["openbao-clients"]' \
  '"bound_service_account_namespace_selector":""' '"audience":"openbao-home-net-unifi"' '"token_bound_cidrs":[]' \
  "$BOTH" '"token_ttl":900' '"token_max_ttl":900' '"token_type":"batch"' \
  '"token_no_default_policy":true' '"token_num_uses":0' '"token_period":0' '"alias_name_source":"serviceaccount_uid"'; do
  case "$rj" in *"$want"*) ;; *) fail "the role lacks $want";; esac
done
ok
[ "$(grep -c "matches a reviewed form" /tmp/run.$N)" = 2 ] || { cat /tmp/run.$N >&2; fail "run $N: not both policies reviewed"; }
echo "1: first run -> both policies and the role; second run -> a reviewed form each"

SYN=s1nth3t1cS1nth3t1cS1nth3t1cS1nth
printf '%s' "$SYN" | bao kv put -mount=af estate/unifi api_token=- >/dev/null
printf '%s' "other" | bao kv put -mount=af estate/proxmox api_token=- >/dev/null
printf '%s' "psk" | bao kv put -mount=af estate/wifi psk=- >/dev/null
WSYN=w1f1Synth3t1cGu3stPassphras3old
WSYN2=w1f1Synth3t1cGu3stPassphras3new
seed_wifi() { printf '%s' "$WSYN" | bao kv put -mount=af estate/unifi-guest-wifi ssid=Synthetic network=Guest vlan=60 \
  passphrase=- >/dev/null; }
seed_wifi
ok
if grep -q -e "$SYN" -e "$WSYN" -e "$WSYN2" /tmp/run.*; then fail "a value appeared in the Job output"; fi

# A projected ServiceAccount token as the TokenRequest API shapes it. The signature is not checked by OpenBao (no
# pem_keys: the TokenReview is the check), so any bytes do.
b64url() { base64 | tr -d '\n=' | tr '/+' '_-'; }
jwt() {  # SA NAMESPACE AUDIENCE
  now="$(date +%s)"
  printf '%s.%s.%s' "$(printf '{"alg":"RS256","kid":"test"}' | b64url)" \
    "$(printf '{"aud":["%s"],"exp":%d,"iat":%d,"nbf":%d,"iss":"https://kubernetes.default.svc.cluster.local","sub":"system:serviceaccount:%s:%s","kubernetes.io":{"namespace":"%s","serviceaccount":{"name":"%s","uid":"uid-%s-%s"}}}' \
      "$3" $((now + 600)) "$now" "$now" "$2" "$1" "$2" "$1" "$2" "$1" | b64url)" \
    "$(printf 'no-signature' | b64url)"
}
GOOD="$(jwt home-net-unifi openbao-clients openbao-home-net-unifi)"
: > /tmp/reviews.log
# The runbook's pipeline, kubectl's part played by printf: the JWT on stdin, the vault token in a variable only.
got="$(BAO_TOKEN="$(printf '%s' "$GOOD" | BAO_TOKEN= bao write -field=token auth/kubernetes/login role=home-net-unifi jwt=-)" \
  bao kv get -mount=af -field=api_token estate/unifi)" || fail "the runbook's login and read failed"
[ "$got" = "$SYN" ] || fail "the runbook's read returned something else"
[ -s /tmp/reviews.log ] || fail "the login did not go through the TokenReview"
T="$(printf '%s' "$GOOD" | BAO_TOKEN= bao write -field=token auth/kubernetes/login role=home-net-unifi jwt=-)"
L="$(bao token lookup -format=json "$T" | tr -d '[:space:]')"
for want in '"policies":["home-net-unifi-guest-wifi","home-net-unifi-read"]' '"type":"batch"' '"renewable":false' '"orphan":true' \
  '"service_account_name":"home-net-unifi"' '"service_account_namespace":"openbao-clients"' '"role":"home-net-unifi"'; do
  case "$L" in *"$want"*) ;; *) fail "the login's token lacks $want";; esac
done
ttl="$(echo "$L" | sed -n 's/.*"ttl":\([0-9]*\).*/\1/p')"
[ -n "$ttl" ] && [ "$ttl" -gt 0 ] && [ "$ttl" -le 900 ] || fail "the login's token lives $ttl s, not at most 900"
refused() {  # JWT WHY OPENBAO'S-REASON
  if printf '%s' "$1" | BAO_TOKEN= bao write -field=token auth/kubernetes/login role=home-net-unifi jwt=- >/tmp/l 2>&1; then
    fail "a login was accepted: $2"
  fi
  grep -q 'Code: 403' /tmp/l && grep -qF "$3" /tmp/l || { cat /tmp/l >&2; fail "refused for another reason: $2"; }
}
AUD_REFUSED="invalid audience (aud) claim"
refused "$(jwt intruder openbao-clients openbao-home-net-unifi)" "another ServiceAccount" "service account name not authorized"
refused "$(jwt home-net-unifi default openbao-home-net-unifi)" "another namespace" "namespace not authorized"
refused "$(jwt home-net-unifi openbao-clients https://kubernetes.default.svc.cluster.local)" "the API server's audience" "$AUD_REFUSED"
refused "$(jwt home-net-unifi openbao-clients openbao-workbricks-release-secrets)" "another role's audience" "$AUD_REFUSED"
echo "2: login -> a 15-minute batch token with the two policies alone; other identities and audiences refused"

allowed() { BAO_TOKEN="$T" "$@" >/dev/null 2>&1 || fail "denied but should be allowed: $*"; }
denied() {
  if BAO_TOKEN="$T" "$@" >/dev/null 2>/tmp/err; then fail "allowed but should be denied: $*"; fi
  grep -qi "permission denied\|403" /tmp/err || { cat /tmp/err >&2; fail "not a 403: $*"; }
}
allowed bao read af/data/estate/unifi
allowed bao kv get -mount=af -field=api_token estate/unifi
denied bao read af/data/estate/proxmox
denied bao read af/data/estate/wifi
denied bao read af/metadata/estate/unifi
denied bao list af/metadata/estate
denied bao list af/metadata
denied bao kv put -cas=0 -mount=af estate/unifi probe=x
denied bao kv put -mount=af estate/unifi probe=x
denied bao kv patch -mount=af estate/unifi probe=x
denied bao delete af/data/estate/unifi
denied bao write af/destroy/estate/unifi versions=1
denied bao write af/undelete/estate/unifi versions=1
denied bao read sys/policy
denied bao read sys/mounts
denied bao read sys/auth
denied bao read "$R"
denied bao token lookup
denied bao token create -ttl=1m
denied bao write sys/capabilities-self paths=auth/token/create
denied bao read sys/storage/raft/snapshot
[ "$(bao kv get -mount=af -field=api_token estate/unifi)" = "$SYN" ] || fail "the probes changed the document"

# The guest Wi-Fi document: read, and the check-and-set update `unifi_key.py put-guest-wifi` sends (every field
# written back, the passphrase from stdin). OpenBao refuses a stale check-and-set itself.
W=estate/unifi-guest-wifi
wver() { bao kv metadata get -format=json -mount=af "$W" | tr -d '[:space:]' | sed -n 's/.*"current_version":\([0-9]*\).*/\1/p'; }
allowed bao read af/data/estate/unifi-guest-wifi
[ "$(BAO_TOKEN="$T" bao kv get -mount=af -field=passphrase "$W")" = "$WSYN" ] || fail "the guest read returned something else"
printf '%s' "$WSYN2" | allowed bao kv put -mount=af -cas=1 "$W" ssid=Synthetic network=Guest vlan=60 passphrase=-
[ "$(wver)" = 2 ] || fail "the check-and-set update did not write version 2"
[ "$(bao kv get -mount=af -field=passphrase "$W")" = "$WSYN2" ] || fail "the update did not store the new value"
[ "$(bao kv get -mount=af -field=vlan "$W")" = 60 ] || fail "the update lost a field"
if printf 'x' | BAO_TOKEN="$T" bao kv put -mount=af -cas=1 "$W" passphrase=- >/dev/null 2>/tmp/err; then
  fail "a stale check-and-set was accepted"
fi
grep -q "check-and-set" /tmp/err || { cat /tmp/err >&2; fail "a stale check-and-set refused for another reason"; }
denied bao kv patch -method=patch -mount=af "$W" probe=x
denied bao delete af/data/estate/unifi-guest-wifi
denied bao write af/delete/estate/unifi-guest-wifi versions=1
denied bao write af/destroy/estate/unifi-guest-wifi versions=1
denied bao write af/undelete/estate/unifi-guest-wifi versions=1
denied bao read af/metadata/estate/unifi-guest-wifi
denied bao write af/metadata/estate/unifi-guest-wifi max_versions=1
denied bao delete af/metadata/estate/unifi-guest-wifi
denied bao list af/metadata/estate/
denied bao kv put -mount=af estate/unifi-guest-wifi2 probe=x
denied bao kv put -mount=af estate/unifi-guest-wifi/sub probe=x
denied bao kv put -mount=af estate/unifi-guest probe=x
denied bao kv put -mount=af -cas=1 estate/unifi probe=x
[ "$(wver)" = 2 ] || fail "a refused probe wrote a guest version"
# Update without create: once the document is gone the policy cannot make it again.
bao kv metadata delete -mount=af "$W" >/dev/null
printf 'x' | denied bao kv put -mount=af "$W" passphrase=-
printf 'x' | denied bao kv put -mount=af -cas=0 "$W" passphrase=-
if bao kv get -mount=af "$W" >/dev/null 2>&1; then fail "a refused create made the guest document"; fi
seed_wifi
[ "$(bao kv metadata get -format=json -mount=af estate/unifi | tr -d '[:space:]' | sed -n 's/.*"current_version":\([0-9]*\).*/\1/p')" = 1 ] \
  || fail "the probes wrote a version"
# The check's own bodies for its two probes that are not reads (unifi_key.WRITE_PROBE, and an empty creation).
WRITE='{"options":{"cas":9007199254740991},"data":{"probe":"x"}}'
printf '%s' "$WRITE" | denied bao write af/data/estate/unifi -
printf '{}' | denied bao write auth/token/create -
# The read policy drifted to allow both, under its own name: the login still gives a batch token with the
# two policies alone, which the check's gate lets through to the probes.
bao policy write home-net-unifi-read - >/dev/null <<'P'
path "af/data/estate/unifi" { capabilities = ["read", "create", "update"] }
path "auth/token/create" { capabilities = ["create", "update", "sudo"] }
P
D="$(printf '%s' "$GOOD" | BAO_TOKEN= bao write -field=token auth/kubernetes/login role=home-net-unifi jwt=-)"
DL="$(bao token lookup -format=json "$D" | tr -d '[:space:]')"
for want in '"policies":["home-net-unifi-guest-wifi","home-net-unifi-read"]' '"type":"batch"'; do
  case "$DL" in *"$want"*) ;; *) fail "the drifted login's token lacks $want";; esac
done
accessors() { bao list -format=json auth/token/accessors | tr -d '[:space:]'; }
A="$(accessors)"
by_openbao() {  # PATH REASON, the body on stdin: the drifted token's call gets OpenBao's own 400, not the policy's 403
  if BAO_TOKEN="$D" bao write "$1" - >/dev/null 2>/tmp/err; then fail "a probe was accepted on a drifted policy: $1"; fi
  grep -q 'Code: 400' /tmp/err && grep -qF "$2" /tmp/err || { cat /tmp/err >&2; fail "refused for another reason: $1"; }
}
printf '{}' | by_openbao auth/token/create "batch tokens cannot create more tokens"
[ "$(accessors)" = "$A" ] || fail "the creation probe minted a token"
NOMATCH="check-and-set parameter did not match the current version"
printf '%s' "$WRITE" | by_openbao af/data/estate/unifi "$NOMATCH"
[ "$(bao kv get -mount=af -field=api_token estate/unifi)" = "$SYN" ] || fail "the write probe changed the document"
bao kv metadata delete -mount=af estate/unifi >/dev/null  # removed between the check's read and its write
printf '%s' "$WRITE" | by_openbao af/data/estate/unifi "$NOMATCH"
if bao kv metadata get -mount=af estate/unifi >/dev/null 2>&1; then fail "the write probe created the document"; fi
printf '%s' '{"options":{"cas":0},"data":{"probe":"x"}}' | BAO_TOKEN="$D" bao write af/data/estate/unifi - >/dev/null \
  || fail "a cas=0 write did not create the removed document"
bao kv metadata get -mount=af estate/unifi >/dev/null 2>&1 || fail "a cas=0 write did not create the removed document"
bao policy write home-net-unifi-read - >/dev/null <<'P'
path "af/data/estate/unifi" { capabilities = ["read"] }
P
echo "3: least privilege -> read af/data/estate/unifi; read and update (no create) af/data/estate/unifi-guest-wifi; on a drifted policy the check's probes change nothing"

bao write "$R" bound_service_account_names=home-net-unifi,intruder bound_service_account_namespace_selector='{"matchLabels":{"any":"ns"}}' \
  audience=other token_bound_cidrs=10.0.0.0/8 token_policies=home-net-unifi-read,default token_type=service token_ttl=4h \
  token_max_ttl=8h token_no_default_policy=false >/dev/null
ok
rj="$(field)"
for want in '"bound_service_account_names":["home-net-unifi"]' '"audience":"openbao-home-net-unifi"' '"token_bound_cidrs":[]' \
  "$BOTH" '"token_type":"batch"' '"token_ttl":900' '"token_max_ttl":900' \
  '"token_no_default_policy":true' '"bound_service_account_namespace_selector":""'; do
  case "$rj" in *"$want"*) ;; *) fail "drift not cleared: $want";; esac
done
refused "$(jwt intruder openbao-clients openbao-home-net-unifi)" "the ServiceAccount the drift had added" \
  "service account name not authorized"
echo "4: role drift -> cleared"

bao policy write home-net-unifi-read - >/dev/null <<'P'
path "af/data/estate/unifi" { capabilities = ["read", "list"] }
P
bao write "$R" bound_service_account_names=marker >/dev/null
if run; then fail "a drifted policy must be refused"; fi
expect "REFUSING: policy home-net-unifi-read"
bao policy read home-net-unifi-read | grep -q '"list"' || fail "the drifted policy was rewritten"
[ "$(bao read -field=bound_service_account_names "$R")" = "[marker]" ] || fail "the role was rewritten after a refusal"
echo "5: read policy drift -> refused, nothing rewritten"

# The guest policy drifted, the read policy at its reviewed form with a comment a rewrite would drop: the run must
# stop at the guard, before either policy or the role is written.
for drift in 'path "af/data/estate/unifi-guest-wifi" { capabilities = ["read", "update", "delete"] }' \
  'path "af/data/estate/unifi-guest-wifi" { capabilities = ["read", "update", "create"] }' \
  'path "af/data/estate/unifi-guest-wifi" { capabilities = ["read", "update"] }
path "af/data/estate/wifi" { capabilities = ["read"] }' \
  'path "af/data/estate/unifi-guest-wifi*" { capabilities = ["read", "update"] }'; do
  printf '# kept unless rewritten\npath "af/data/estate/unifi" { capabilities = ["read"] }\n' \
    | bao policy write home-net-unifi-read - >/dev/null
  printf '%s\n' "$drift" | bao policy write home-net-unifi-guest-wifi - >/dev/null
  bao write "$R" bound_service_account_names=marker >/dev/null
  if run; then fail "a drifted guest policy must be refused: $drift"; fi
  expect "REFUSING: policy home-net-unifi-guest-wifi"
  [ "$(norm home-net-unifi-guest-wifi)" = "$(printf '%s' "$drift" | tr -d '[:space:]')" ] \
    || fail "the drifted guest policy was rewritten"
  bao policy read home-net-unifi-read | grep -q "kept unless rewritten" || fail "the read policy was rewritten"
  [ "$(bao read -field=bound_service_account_names "$R")" = "[marker]" ] || fail "the role was rewritten after a refusal"
done
echo "5b: guest policy drift (a capability, a path, a glob) -> refused, nothing rewritten"
if grep -q -e "$SYN" -e "$WSYN" -e "$WSYN2" /tmp/run.*; then fail "a value appeared in the Job output"; fi
echo "driver: all scenarios passed"
DRIVER
chmod -R a+rX "$WORK"
docker run --rm --network none -u 100:1000 -e HOME=/tmp -v "$WORK:/w:ro" --entrypoint sh "$IMAGE" /w/driver.sh
