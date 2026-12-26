#!/bin/bash
# Integration test of the script that makes the workstation's scoped UniFi key reader
# (kubernetes/apps/infrastructure/security/openbao/home-net-unifi-provision-job.yaml) under the Job's OWN image,
# against a REAL `bao server -dev` in the container, as test-sp-identity-dump-provision.sh. Synthetic values only.
#   1. first run: the policy and the role, every field as written; the second run: "matches a reviewed form".
#   2. the login, through a stand-in for the kube-apiserver's TokenReview (review.sh at 127.0.0.1:8443) that vouches
#      for whatever identity a token claims, so every refusal below is OpenBao's own:
#        - the runbook's own pipeline (jwt=- on stdin) gives a 15-minute batch token with home-net-unifi-read alone,
#          not renewable, for home-net-unifi@openbao-clients, and reads the key;
#        - another ServiceAccount, another namespace, the API server's audience or another OpenBao role's audience:
#          refused.
#   3. least privilege of the login's own token: af/data/estate/unifi only; no metadata, no list, no write (a
#      well-formed check-and-set write too: a malformed one fails on its input before the policy is asked), no
#      delete, no other estate path, no sys/, no token lookup or creation, no raft snapshot. The two probes of
#      `unifi_key.py check` that are not reads, with its own bodies: refused (403); and with the policy drifted to
#      allow both, refused before OpenBao acts (400): a batch token creates no token, and the write's check-and-set
#      version matches no document, the document removed between the check's read and its write included (where
#      a cas=0 write, the probe before, creates it). Nothing is minted or written; the policy is then put back.
#   4. a role changed by hand (another ServiceAccount, a namespace selector, another audience, CIDRs, the default
#      policy, a service token, 4 hours): cleared by the next run.
#   5. a policy changed by hand: refused before anything is rewritten.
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
N=0
run() { N=$((N + 1)); sh /w/provision.sh >/tmp/run.$N 2>&1; }
ok() { run || { cat /tmp/run.$N >&2; fail "run $N"; }; }
expect() { grep -q "$1" /tmp/run.$N || { cat /tmp/run.$N >&2; fail "run $N: expected '$1'"; }; }
field() { bao read -format=json "$R" | tr -d '[:space:]'; }

ok
expect "policy home-net-unifi-read absent"
expect "role home-net-unifi written: home-net-unifi@openbao-clients, audience openbao-home-net-unifi"
[ "$(bao policy read home-net-unifi-read | sed -e 's/^[[:space:]]*#.*$//' | tr -d '[:space:]')" = \
  'path"af/data/estate/unifi"{capabilities=["read"]}' ] || fail "the policy is not the one read"
rj="$(field)"
for want in '"bound_service_account_names":["home-net-unifi"]' '"bound_service_account_namespaces":["openbao-clients"]' \
  '"bound_service_account_namespace_selector":""' '"audience":"openbao-home-net-unifi"' '"token_bound_cidrs":[]' \
  '"token_policies":["home-net-unifi-read"]' '"token_ttl":900' '"token_max_ttl":900' '"token_type":"batch"' \
  '"token_no_default_policy":true' '"token_num_uses":0' '"token_period":0' '"alias_name_source":"serviceaccount_uid"'; do
  case "$rj" in *"$want"*) ;; *) fail "the role lacks $want";; esac
done
ok
expect "matches a reviewed form"
echo "1: first run -> policy and role; second run -> a reviewed form"

SYN=s1nth3t1cS1nth3t1cS1nth3t1cS1nth
printf '%s' "$SYN" | bao kv put -mount=af estate/unifi api_token=- >/dev/null
printf '%s' "other" | bao kv put -mount=af estate/proxmox api_token=- >/dev/null
printf '%s' "psk" | bao kv put -mount=af estate/wifi psk=- >/dev/null
ok
if grep -q "$SYN" /tmp/run.*; then fail "a value appeared in the Job output"; fi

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
for want in '"policies":["home-net-unifi-read"]' '"type":"batch"' '"renewable":false' '"orphan":true' \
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
echo "2: login -> a 15-minute batch token with home-net-unifi-read alone; other identities and audiences refused"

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
[ "$(bao kv metadata get -format=json -mount=af estate/unifi | tr -d '[:space:]' | sed -n 's/.*"current_version":\([0-9]*\).*/\1/p')" = 1 ] \
  || fail "the probes wrote a version"
# The check's own bodies for its two probes that are not reads (unifi_key.WRITE_PROBE, and an empty creation).
WRITE='{"options":{"cas":9007199254740991},"data":{"probe":"x"}}'
printf '%s' "$WRITE" | denied bao write af/data/estate/unifi -
printf '{}' | denied bao write auth/token/create -
# The policy drifted to allow both, under its own name: the login still gives a batch token with
# home-net-unifi-read alone, which the check's gate lets through to the probes.
bao policy write home-net-unifi-read - >/dev/null <<'P'
path "af/data/estate/unifi" { capabilities = ["read", "create", "update"] }
path "auth/token/create" { capabilities = ["create", "update", "sudo"] }
P
D="$(printf '%s' "$GOOD" | BAO_TOKEN= bao write -field=token auth/kubernetes/login role=home-net-unifi jwt=-)"
DL="$(bao token lookup -format=json "$D" | tr -d '[:space:]')"
for want in '"policies":["home-net-unifi-read"]' '"type":"batch"'; do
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
echo "3: least privilege -> read af/data/estate/unifi only; on a drifted policy the check's probes change nothing"

bao write "$R" bound_service_account_names=home-net-unifi,intruder bound_service_account_namespace_selector='{"matchLabels":{"any":"ns"}}' \
  audience=other token_bound_cidrs=10.0.0.0/8 token_policies=home-net-unifi-read,default token_type=service token_ttl=4h \
  token_max_ttl=8h token_no_default_policy=false >/dev/null
ok
rj="$(field)"
for want in '"bound_service_account_names":["home-net-unifi"]' '"audience":"openbao-home-net-unifi"' '"token_bound_cidrs":[]' \
  '"token_policies":["home-net-unifi-read"]' '"token_type":"batch"' '"token_ttl":900' '"token_max_ttl":900' \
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
echo "5: policy drift -> refused, nothing rewritten"
if grep -q "$SYN" /tmp/run.*; then fail "a value appeared in the Job output"; fi
echo "driver: all scenarios passed"
DRIVER
chmod -R a+rX "$WORK"
docker run --rm --network none -u 100:1000 -e HOME=/tmp -v "$WORK:/w:ro" --entrypoint sh "$IMAGE" /w/driver.sh
