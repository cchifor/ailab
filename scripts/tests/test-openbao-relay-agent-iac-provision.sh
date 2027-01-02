#!/usr/bin/env bash
# ADR 0052, condition 10: the provision script of the Relay agent VM applier has run against a REAL OpenBao.
#
#   bash scripts/tests/test-openbao-relay-agent-iac-provision.sh
#
# The script of kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml holds the breakglass root token and generates
# two passphrases that nothing can replace. scripts/tests/test-relay-agent-iac-provision.sh proves its logic against a
# stand-in. THIS one runs it under the Job's OWN image, as the Job's user, on a read-only root and without a capability,
# against a `bao server -dev-tls` in the same container, over TLS with a CA file, as the Job talks to the vault. The
# container has NO NETWORK, so no other vault can be reached whatever the environment says.
#
#   0. no kubernetes/ auth mount, no transit/, af/ as a KV of version 1: REFUSED, nothing written.
#   1. first run: the two keys, the eight policies, the six roles, no login of the bootstrap, two different passphrases of 64 hex
#      characters, no document of Proxmox, no token, and no passphrase in the log.
#   2. second run, and one with generation closed: the key and the passphrases are the same ones.
#   3. the two logins of the bootstrap, opened for four hours: a ServiceAccount's token logs in (the API server's word on it,
#      a TokenReview, is a stand-in's), another account's does not; what each login may do and may not do, judged by the
#      server, and that one of them is good for one request; then the two applier logins, the gate's, the VM agent's, the
#      signer's, and the policy signer's, whose signature over the bytes of a policy the server verifies, and whose token is good
#      for two requests. With a time that is past, too far away or no time the two roles are gone, and nobody logs in.
#   4. role drift is cleared; a policy changed by hand is REFUSED before anything is rewritten, and closes the bootstrap.
#   5. a passphrase that is gone: with generation closed REFUSED and not made anew; one that is only soft-deleted is not
#      overwritten, also while generation is open.
#   6. absent: refused without the confirm value; then every login and document is gone and the keys stay; the second
#      value removes the key of the releases too, never the one of the agents' policy, and the next run with it says that it is gone.
#   A. the applier's own provision Job (kubernetes/apps/tofu-controller-proof/openbao-provision-job.yaml, ADR 0052's change),
#      as soon as it is in the tree: created once, the same afterwards, never made anew once generation is closed.
#
# NOT COVERED: a TokenReview by a real API server (there is no Kubernetes here) and the unseal. It needs docker, so it
# is not in scripts/relay-agent-offline-check.sh; .gitea/workflows/manifests.yaml runs it. Exit non-zero on the first
# broken expectation.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MANIFEST="$ROOT/kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml"
PROOF="${TOFU_CONTROLLER_PROOF_JOB:-$ROOT/kubernetes/apps/tofu-controller-proof/openbao-provision-job.yaml}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }
PY=python3
command -v python3 >/dev/null 2>&1 || PY=python

# The script and the settings from the manifest; the image and the user from the Job.
extract() { # <manifest> <script file> -> image, user, group
  "$PY" - "$(native "$1")" "$(native "$2")" <<'PY'
import sys, yaml
sys.stdout.reconfigure(newline="\n")
docs = [d for d in yaml.safe_load_all(open(sys.argv[1], encoding="utf-8")) if d]
(script,) = [d["data"]["provision.sh"] for d in docs if d["kind"] == "ConfigMap" and "provision.sh" in d.get("data", {})]
open(sys.argv[2], "w", encoding="utf-8", newline="\n").write(script)
(job,) = [d for d in docs if d["kind"] == "Job"]
pod = job["spec"]["template"]["spec"]
(container,) = pod["containers"]
print(container["image"], pod["securityContext"]["runAsUser"], pod["securityContext"]["runAsGroup"])
PY
}
read -r IMAGE RUN_USER RUN_GROUP < <(extract "$MANIFEST" "$WORK/provision.sh")
case "$IMAGE" in quay.io/openbao/openbao:*@sha256:*) ;; *) echo "the Job's image is not OpenBao's by tag and digest: $IMAGE" >&2; exit 1 ;; esac
if [ -f "$PROOF" ]; then
  read -r PROOF_IMAGE _ < <(extract "$PROOF" "$WORK/proof.sh")
  [ "$PROOF_IMAGE" = "$IMAGE" ] || { echo "the two Jobs pin different images: $PROOF_IMAGE, $IMAGE" >&2; exit 1; }
fi

cat >"$WORK/driver.sh" <<'DRIVER'
set -eu
fail() { echo "FAIL: $*" >&2; exit 1; }
mkdir /tmp/tls
bao server -dev-tls -dev-tls-cert-dir=/tmp/tls -dev-root-token-id=root -dev-no-store-token >/tmp/server.log 2>&1 &
export BAO_ADDR=https://127.0.0.1:8200 BAO_CACERT=/tmp/tls/vault-ca.pem BAO_TOKEN=root
i=0
until bao status >/dev/null 2>&1; do
  i=$((i + 1))
  [ $i -lt 100 ] || { cat /tmp/server.log >&2; fail "the dev server did not start"; }
  sleep 0.2
done

KEY=sample-host-release
SDN=af-app-relay-agent-iac-sdn VM=af-app-relay-agent-iac-vm GATE=af-app-relay-agent-vm-gate AGENT=af-app-relay-vm-agent
BOOT=relay-agent-iac-bootstrap SIGNER=relay-agent-host-signer READER=relay-agent-release-key-read
FLEET=relay-agent-policy-signer FLEET_KEY=relay-fleet-policy
POLICIES="$SDN $VM $GATE $AGENT $BOOT $SIGNER $READER $FLEET"
DIGEST=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= # 32 zero bytes: a SHA-256-sized input
N=0
SCRIPT="$(cat /w/provision.sh && echo .)" || fail "the script cannot be read" # whole, with its last newline, as the Job's command reads it
SCRIPT="${SCRIPT%.}"
run() { # [NAME=value...] ; the Job's settings, and what changes in them. The shell gets the script as the Job's command gives it
  N=$((N + 1))
  env RELAY_AGENT_IAC_PROVISION_MODE=present RELAY_AGENT_IAC_ABSENT_CONFIRM= RELAY_AGENT_IAC_STATE_MAY_GENERATE=true \
    RELAY_AGENT_HOST_SIGNING_KEY=$KEY RELAY_AGENT_HOST_SIGNING_KEY_PREVIOUS= RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL= "$@" sh -c "$SCRIPT" >/tmp/run.$N 2>&1
}
good() { run "$@" || { cat /tmp/run.$N >&2; fail "run $N must pass"; }; }
refused() { # <words of the refusal> [NAME=value...]
  words="$1"; shift
  if run "$@"; then cat /tmp/run.$N >&2; fail "run $N must be refused: $words"; fi
  grep -q "$words" /tmp/run.$N || { cat /tmp/run.$N >&2; fail "run $N: expected '$words'"; }
}
flat() { tr -d '[:space:]'; }
there() { bao policy list -format=json | grep -q "\"$1\""; }
nothing_written() {
  for p in $POLICIES; do if there $p; then fail "$1: a refused run wrote the policy $p"; fi; done
  no_bootstrap "$1"
}
no_bootstrap() { # neither login and no token role, by the server's lists
  for r in $BOOT $READER; do
    if bao read auth/kubernetes/role/$r >/dev/null 2>&1; then fail "$1: the login $r is there"; fi
  done
  if bao list -format=json auth/token/roles 2>/dev/null | grep -q '"'; then fail "$1: a token role is there"; fi
}
in_seconds() { date -u -d "@$(($(date +%s) + $1))" +%Y-%m-%dT%H:%M:%SZ; }
passphrase() { bao kv get -mount=af -field=passphrase relay-agent-iac/state-encryption-$1; }
version() { bao kv metadata get -mount=af -format=json relay-agent-iac/state-encryption-$1 | flat | sed -n 's/.*"current_version":\([0-9]*\).*/\1/p'; }
public() { bao read -format=json transit/keys/$KEY | grep public_key; bao read -format=json transit/keys/$FLEET_KEY | grep public_key; }

# ---- 0. the mounts that are not this Job's
refused "the kubernetes/ auth mount is absent"
nothing_written 0
bao auth enable kubernetes >/dev/null
refused "the transit/ engine is absent"
bao secrets enable transit >/dev/null
refused "the af/ engine is absent"
bao secrets enable -path=af -version=1 kv >/dev/null
refused "but not version 2"
nothing_written 0
bao secrets disable af >/dev/null
bao secrets enable -path=af kv-v2 >/dev/null
bao kv put -mount=af estate/other marker=1 >/dev/null
sleep 1 # a fresh KV v2 upgrades itself before it answers
echo "0: a mount that is missing or of another kind -> refused, nothing written"

# ---- 1. first run
tokens() { bao list -format=json auth/token/accessors | flat | tr ',' '\n' | grep -c .; }
before="$(tokens)"
good
[ "$(tokens)" = "$before" ] || fail "the run minted a token"
short_login() { # <role> <namespace> <audience> <requests> ; a login of ten minutes, as the server says it
  j="$(bao read -format=json auth/kubernetes/role/$1 | flat)"
  for want in "\"bound_service_account_names\":\[\"$1\"\]" "\"bound_service_account_namespaces\":\[\"$2\"\]" "\"audience\":\"$3\"" \
    '"bound_service_account_namespace_selector":""' "\"token_policies\":\[\"$1\"\]" '"token_ttl":600[,}]' '"token_max_ttl":600[,}]' \
    '"token_explicit_max_ttl":600[,}]' '"token_no_default_policy":true' '"token_period":0[,}]' "\"token_num_uses\":$4[,}]" \
    '"token_type":"service"' '"token_bound_cidrs":\[\]' '"alias_name_source":"serviceaccount_uid"'; do
    echo "$j" | grep -q "$want" || fail "login $1: want $want in $j"
  done
}
check_vault() {
  j="$(bao read -format=json transit/keys/$KEY | flat)"
  for want in '"type":"ecdsa-p256"' '"exportable":false' '"allow_plaintext_backup":false' '"deletion_allowed":false'; do
    echo "$j" | grep -q "$want" || fail "the key: want $want"
  done
  j="$(bao read -format=json transit/keys/$FLEET_KEY | flat)"
  for want in '"type":"ed25519"' '"exportable":false' '"allow_plaintext_backup":false' '"deletion_allowed":false' '"imported_key":false' \
    '"auto_rotate_period":0[,}]' '"latest_version":1[,}]'; do
    echo "$j" | grep -q "$want" || fail "the key of the agents' policy: want $want"
  done
  short_login $FLEET relay-agent-release openbao-relay-fleet-policy 2
  for p in $POLICIES; do there $p || fail "policy $p is not there"; done
  for row in "$SDN relay-agent-iac-sdn-eso relay-agent-sdn" "$VM relay-agent-iac-vm-eso relay-agent-vm" \
    "$GATE relay-agent-gate-eso relay-agent-gate" "$AGENT relay-vm-agent-eso relay-vm-agent openbao-relay-vm-agent" \
    "$SIGNER relay-agent-host-signer relay-agent-release"; do
    set -- $row
    j="$(bao read -format=json auth/kubernetes/role/$1 | flat)"
    for want in "\"bound_service_account_names\":\[\"$2\"\]" "\"bound_service_account_namespaces\":\[\"$3\"\]" \
      "\"token_policies\":\[\"$1\"\]" '"bound_service_account_namespace_selector":""' '"token_ttl":3600[,}]' \
      '"alias_name_source":"serviceaccount_uid"'; do
      echo "$j" | grep -q "$want" || fail "role $1: want $want in $j"
    done
    end="${4:+3600}" # the token of a login with an audience ends for good after an hour; the others set no end
    for want in "\"token_max_ttl\":${end:-0}[,}]" "\"token_explicit_max_ttl\":${end:-0}[,}]"; do
      echo "$j" | grep -q "$want" || fail "role $1: want $want in $j"
    done
    if echo "$j" | grep -q '"token_bound_cidrs":\["'; then fail "role $1 kept its CIDRs"; fi
    [ "$(echo "$j" | sed -n 's/.*"audience":"\([^"]*\)".*/\1/p')" = "${4:-}" ] || fail "role $1: want the audience '${4:-}' in $j"
  done
}
check_vault
no_bootstrap "the first run"
P_SDN="$(passphrase sdn)" P_VM="$(passphrase vm)" PUB="$(public)"
for p in "$P_SDN" "$P_VM"; do
  [ "${#p}" -eq 64 ] || fail "a passphrase has ${#p} characters"
  case "$p" in *[!0-9a-f]*) fail "a passphrase is not lowercase hex" ;; esac
  if grep -qF "$p" /tmp/run.*; then fail "a passphrase is in the log"; fi
done
[ "$P_SDN" != "$P_VM" ] || fail "the two passphrases are the same"
[ "$(bao kv list -mount=af -format=json relay-agent-iac | flat)" = '["state-encryption-sdn","state-encryption-vm"]' ] || fail "another document was written"
if bao kv list -mount=af relay-agent-vm >/dev/null 2>&1; then fail "a provider document was written"; fi
echo "1: keys, policies, roles and two passphrases; no login of the bootstrap, no Proxmox document, no token, nothing secret in the log"

# ---- 2. again, and with generation closed
unchanged() { [ "$(passphrase sdn)" = "$P_SDN" ] && [ "$(passphrase vm)" = "$P_VM" ] && [ "$(version sdn)" = 1 ] && [ "$(public)" = "$PUB" ] || fail "$1 changed a passphrase or the key"; }
good
unchanged "a second run"
good RELAY_AGENT_IAC_STATE_MAY_GENERATE=false
unchanged "a run with generation closed"
check_vault
echo "2: every later run leaves the key and the passphrases as they are"

# ---- 3. what each login may do, by the server's word
T=
may() { d="$1"; shift; BAO_TOKEN="$T" "$@" >/tmp/may.out 2>&1 || { cat /tmp/may.out >&2; fail "$WHO may not $d"; }; }
denied() { # a 403, and not any other error
  d="$1"; shift
  if BAO_TOKEN="$T" "$@" >/tmp/denied.out 2>&1; then fail "$WHO was allowed to $d"; fi
  grep -q 'Code: 403' /tmp/denied.out && grep -q 'permission denied' /tmp/denied.out || { cat /tmp/denied.out >&2; fail "$WHO, $d: failed, but not with a 403"; }
}
# The API server's part: a stand-in answers every TokenReview with the account that is named in /tmp/reviewed. What OpenBao
# makes of a ServiceAccount's token is its own.
nc -lk -p 8001 -e sh /w/review.sh &
bao write auth/kubernetes/config kubernetes_host=http://127.0.0.1:8001 disable_local_ca_jwt=true kubernetes_ca_cert=@/tmp/tls/vault-ca.pem >/dev/null
b64() { printf '%s' "$1" | base64 | tr -d '\n=' | tr '+/' '-_'; }
AUD=relay-agent-bootstrap # the audience of the next token
cluster_token() { # <ServiceAccount> [namespace] ; sets JWT
  printf '%s' "$AUD" >/tmp/audience
  printf '%s' "${2:-relay-agent-bootstrap}:$1" >/tmp/reviewed
  now=$(date +%s)
  JWT="$(b64 '{"alg":"RS256","kid":"k"}').$(b64 "{\"iss\":\"x\",\"sub\":\"system:serviceaccount:${2:-relay-agent-bootstrap}:$1\",\"iat\":$now,\"nbf\":$now,\"exp\":$((now + 600)),\"aud\":[\"$AUD\"],\"kubernetes.io\":{\"namespace\":\"${2:-relay-agent-bootstrap}\",\"serviceaccount\":{\"name\":\"$1\",\"uid\":\"uid-of-$1\"}}}").$(b64 'a signature that only the API server could judge, so nobody here does')"
}
sa_login() { # <role> <ServiceAccount> [namespace] ; sets T and ACCESSOR
  cluster_token "$2" "${3:-}"
  minted="$(BAO_TOKEN= bao write -format=json auth/kubernetes/login role=$1 jwt="$JWT" 2>/tmp/login.err)" || return 1
  T="$(echo "$minted" | sed -n 's/.*"client_token": "\([^"]*\)".*/\1/p' | head -1)"
  ACCESSOR="$(echo "$minted" | sed -n 's/.*"accessor": "\([^"]*\)".*/\1/p' | head -1)"
  [ -n "$T" ] && [ -n "$ACCESSOR" ]
}
no_login() { # <words of the refusal> <role> <ServiceAccount> [namespace]
  words="$1"; shift
  if sa_login "$@"; then fail "$2 of ${3:-relay-agent-bootstrap} logged in as $1"; fi
  grep -q "$words" /tmp/login.err || { cat /tmp/login.err >&2; fail "$2 as $1: refused, but not with '$words'"; }
}
for r in $BOOT $READER; do no_login "invalid role name" $r $r; done
UNTIL="$(in_seconds 14400)"
bao write auth/token/roles/$BOOT allowed_policies="$BOOT" >/dev/null # of the earlier form of the Job
good RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$UNTIL"
if bao list -format=json auth/token/roles 2>/dev/null | grep -q '"'; then fail "the token role of the earlier form is still there"; fi
[ "$(bao list -format=json auth/kubernetes/role | flat)" = "[\"$SDN\",\"$VM\",\"$GATE\",\"$AGENT\",\"$SIGNER\",\"$BOOT\",\"$FLEET\",\"$READER\"]" ] || fail "the roles are not the eight: $(bao list -format=json auth/kubernetes/role | flat)"
check_vault
short_login $BOOT relay-agent-bootstrap relay-agent-bootstrap 0
short_login $READER relay-agent-bootstrap relay-agent-bootstrap 1
no_login "service account name not authorized" $BOOT $READER
no_login "service account name not authorized" $READER $BOOT
no_login "service account name not authorized" $BOOT $SIGNER
AUD=https://the-api-server.invalid
for r in $BOOT $READER; do no_login "audience" $r $r; done
AUD=relay-agent-bootstrap
no_login "namespace not authorized" $BOOT $BOOT relay-agent-vm
sa_login $BOOT $BOOT || { cat /tmp/login.err >&2; fail "the bootstrap's own account did not log in"; }
WHO="the bootstrap login"
look="$(bao token lookup -format=json -accessor "$ACCESSOR" | flat)" # by its accessor: no token is in an argument or in a message
echo "$look" | grep -q '"orphan":true' && echo "$look" | grep -q "\"policies\":\[\"$BOOT\"\]" && echo "$look" | grep -q '"explicit_max_ttl":600[,}]' || fail "it is not orphan, with that policy alone and an end after ten minutes"
ttl="$(echo "$look" | sed -n 's/.*"ttl":\([0-9]*\).*/\1/p')"
[ "$ttl" -le 600 ] && [ "$ttl" -gt 500 ] || fail "$WHO lives $ttl seconds, not ten minutes"
denied "renew itself" bao write -f auth/token/renew-self
for doc in relay-agent-iac/pve-sdn relay-agent-iac/pve-vm relay-agent-vm/provider-test relay-agent-vm/provider relay-agent-iac/host-facts; do
  echo '{"data":{"api_token":"a@pve!b=made-up"}}' >/tmp/doc.json
  may "write $doc" bao write af/data/$doc @/tmp/doc.json
  may "write $doc again" bao write af/data/$doc @/tmp/doc.json
  denied "read $doc" bao read af/data/$doc
done
for part in auth/kubernetes/role/$SDN auth/kubernetes/role/$VM auth/kubernetes/role/$GATE auth/kubernetes/role/$AGENT auth/kubernetes/role/$SIGNER \
  af/metadata/relay-agent-iac/state-encryption-sdn af/metadata/relay-agent-iac/state-encryption-vm; do may "see that $part is there" bao read $part; done
may "ask what it may do" bao write sys/capabilities-self paths=af/data/relay-agent-iac/pve-sdn
denied "read a passphrase" bao read af/data/relay-agent-iac/state-encryption-sdn
denied "write a passphrase" bao write af/data/relay-agent-iac/state-encryption-sdn @/tmp/doc.json
denied "write another document" bao write af/data/estate/other @/tmp/doc.json
denied "change a role" bao write auth/kubernetes/role/$SDN token_ttl=2h
denied "read a policy" bao policy read $SDN
denied "open its own role for longer" bao write auth/kubernetes/role/$BOOT token_ttl=2h
denied "mint a token" bao token create -ttl=1m
denied "sign" bao write transit/sign/$KEY/sha2-256 input=$DIGEST prehashed=true
may "end itself" bao token revoke -self
if bao token lookup -accessor "$ACCESSOR" >/dev/null 2>&1; then fail "the bootstrap login survived"; fi

login() { T="$(bao token create -orphan -no-default-policy -policy=$1 -ttl=5m -field=token)"; WHO="the login $1"; }
ALL="relay-agent-iac/pve-sdn relay-agent-iac/pve-vm relay-agent-iac/state-encryption-sdn relay-agent-iac/state-encryption-vm relay-agent-vm/provider-test relay-agent-vm/provider relay-agent-iac/host-facts estate/other"
reads_only() { # <documents>
  for doc in $ALL; do
    case " $1 " in *" $doc "*) may "read $doc" bao read af/data/$doc ;; *) denied "read $doc" bao read af/data/$doc ;; esac
    denied "write $doc" bao write af/data/$doc @/tmp/doc.json
  done
}
login $SDN; reads_only "relay-agent-iac/pve-sdn relay-agent-iac/state-encryption-sdn"
login $VM; reads_only "relay-agent-iac/pve-vm relay-agent-iac/state-encryption-vm"
login $GATE; reads_only "relay-agent-vm/provider-test"
login $AGENT; reads_only "relay-agent-vm/provider"
login $SIGNER; reads_only "relay-agent-iac/host-facts"
may "sign a digest" bao write transit/sign/$KEY/sha2-256 input=$DIGEST prehashed=true
may "read the public key" bao read transit/keys/$KEY
denied "sign on the unsuffixed path" bao write transit/sign/$KEY input=$DIGEST prehashed=true
denied "export the key" bao read transit/export/signing-key/$KEY
denied "rotate the key" bao write -f transit/keys/$KEY/rotate
denied "allow the key's deletion" bao write transit/keys/$KEY/config deletion_allowed=true
# The login that each Proxmox host makes: one policy, ten minutes, one request.
sa_login $READER $READER || { cat /tmp/login.err >&2; fail "the account that reads the release key did not log in"; }
WHO="the login that reads the release key"
look="$(bao token lookup -format=json -accessor "$ACCESSOR" | flat)"
echo "$look" | grep -q '"orphan":true' && echo "$look" | grep -q "\"policies\":\[\"$READER\"\]" && echo "$look" | grep -q '"num_uses":1[,}]' || fail "$WHO is not orphan, with that policy alone and one use"
ttl="$(echo "$look" | sed -n 's/.*"ttl":\([0-9]*\).*/\1/p')"
[ "$ttl" -le 600 ] && [ "$ttl" -gt 500 ] || fail "$WHO lives $ttl seconds, not ten minutes"
may "read the public key" bao read transit/keys/$KEY
denied "read it a second time" bao read transit/keys/$KEY
if bao token lookup -accessor "$ACCESSOR" >/dev/null 2>&1; then fail "$WHO survived its one request"; fi
login $READER # the policy alone, with more than one request to ask with
may "read the public key" bao read transit/keys/$KEY
reads_only ""
denied "sign" bao write transit/sign/$KEY/sha2-256 input=$DIGEST prehashed=true
denied "export the key" bao read transit/export/signing-key/$KEY
denied "rotate the key" bao write -f transit/keys/$KEY/rotate
denied "read another key" bao read transit/keys/another
denied "mint a token" bao token create -ttl=1m
denied "renew itself" bao write -f auth/token/renew-self
# The login that signs the policy of Relay's agents: its own audience, one policy, two requests.
no_login "audience" $FLEET $FLEET relay-agent-release
AUD=openbao-relay-fleet-policy
no_login "service account name not authorized" $FLEET $SIGNER relay-agent-release
no_login "namespace not authorized" $FLEET $FLEET relay-agent-vm
sa_login $FLEET $FLEET relay-agent-release || { cat /tmp/login.err >&2; fail "the policy signer's own account did not log in"; }
AUD=relay-agent-bootstrap
WHO="the login that signs the policy"
look="$(bao token lookup -format=json -accessor "$ACCESSOR" | flat)"
echo "$look" | grep -q '"orphan":true' && echo "$look" | grep -q "\"policies\":\[\"$FLEET\"\]" && echo "$look" | grep -q '"num_uses":2[,}]' || fail "$WHO is not orphan, with that policy alone and two uses"
# The bytes of a policy, as the signer sends them: the schema, a zero byte, the policy. And the version of the key with them.
BYTES="$(printf 'relay.standard-fleets/v1\000{"schema":"relay.standard-fleets/v1"}' | base64 | tr -d '\n')"
half="$(BAO_TOKEN="$T" bao read -format=json transit/keys/$FLEET_KEY | flat | sed -n 's/.*"public_key":"\([^"]*\)".*/\1/p')"
[ "$(printf '%s' "$half" | base64 -d | wc -c)" -eq 32 ] || fail "the public half is not 32 bytes in base64"
signed="$(BAO_TOKEN="$T" bao write -field=signature transit/sign/$FLEET_KEY input="$BYTES" key_version=1)" || fail "$WHO may not sign"
case "$signed" in vault:v1:*) ;; *) fail "the signature begins with $(printf '%.10s' "$signed")" ;; esac
[ "$(printf '%s' "${signed#vault:v1:}" | base64 -d | wc -c)" -eq 64 ] || fail "the signature is not 64 bytes in base64"
bao write -format=json transit/verify/$FLEET_KEY input="$BYTES" signature="$signed" | flat | grep -q '"valid":true' || fail "the server does not verify the signature"
[ "$(bao write -field=signature transit/sign/$FLEET_KEY input="$BYTES")" = "$signed" ] || fail "a second signature over the same bytes is another one"
denied "sign a third time with one login" bao write transit/sign/$FLEET_KEY input="$BYTES"
if bao token lookup -accessor "$ACCESSOR" >/dev/null 2>&1; then fail "$WHO survived its two requests"; fi
login $FLEET # the policy alone, with more than two requests to ask with
may "read the public half" bao read transit/keys/$FLEET_KEY
may "sign" bao write transit/sign/$FLEET_KEY input="$BYTES"
reads_only ""
denied "sign with the key of the host releases" bao write transit/sign/$KEY/sha2-256 input=$DIGEST prehashed=true
denied "read the key of the host releases" bao read transit/keys/$KEY
denied "sign on a path of another hash" bao write transit/sign/$FLEET_KEY/sha2-256 input="$BYTES"
denied "export the key" bao read transit/export/signing-key/$FLEET_KEY
denied "back the key up" bao read transit/backup/$FLEET_KEY
denied "rotate the key" bao write -f transit/keys/$FLEET_KEY/rotate
denied "allow the key's deletion" bao write transit/keys/$FLEET_KEY/config deletion_allowed=true
denied "mint a token" bao token create -ttl=1m
denied "renew itself" bao write -f auth/token/renew-self
login $SIGNER
denied "sign the policy" bao write transit/sign/$FLEET_KEY input="$BYTES"
# Closed again: by the word, by a time that is past (the same value, later), and by one that no run accepts.
good RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL=closed
no_bootstrap "closed"
for r in $BOOT $READER; do no_login "invalid role name" $r $r; done
short="$(in_seconds 60)" # a run takes some seconds, on a busy machine many
begun=$(date +%s)
good RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$short"
bao read auth/kubernetes/role/$BOOT >/dev/null || fail "a time in a minute did not open"
sleep $((begun + 62 - $(date +%s)))
good RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$short"
no_bootstrap "the same time, later"
good RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$UNTIL"
for time in "$(in_seconds 43500)" tomorrow; do
  refused "REFUSING: RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL is neither" RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$time"
  no_bootstrap "the time $time"
done
good RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$(in_seconds 43000)"
bao read auth/kubernetes/role/$READER >/dev/null || fail "a time just under twelve hours away did not open"
good
no_bootstrap "no time"
echo "3: each login does what its job needs and is refused everything else; the two of the bootstrap are there for their hours only"

# ---- 4. drift
bao write auth/kubernetes/role/$VM bound_service_account_names="relay-agent-iac-vm-eso,other" bound_service_account_namespaces="*" \
  bound_service_account_namespace_selector='{"matchLabels":{"a":"b"}}' token_policies="$VM,$SDN" token_ttl=24h token_bound_cidrs=10.0.0.0/8 >/dev/null
bao write auth/kubernetes/role/$BOOT bound_service_account_names="*" bound_service_account_namespaces="*" token_policies="$BOOT,default" token_ttl=24h >/dev/null
good
check_vault
no_bootstrap "the drift"
printf 'path "af/data/*" { capabilities = ["read"] }\n' | bao policy write $GATE - >/dev/null
bao write auth/kubernetes/role/$BOOT bound_service_account_names="*" bound_service_account_namespaces="*" token_policies=$BOOT >/dev/null
refused "REFUSING: policy $GATE does not match" RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$UNTIL"
bao policy read $GATE | grep -qF 'af/data/*' || fail "the changed policy was rewritten after a refusal"
no_bootstrap "a refusal"
bao policy delete $GATE >/dev/null
good
check_vault
unchanged "the drift"
echo "4: role drift is cleared; a changed policy is refused before anything is rewritten, and closes the bootstrap"

# ---- 5. a passphrase that is gone
bao kv delete -mount=af relay-agent-iac/state-encryption-sdn >/dev/null
refused "is missing and generation is closed" RELAY_AGENT_IAC_STATE_MAY_GENERATE=false
refused "neither readable nor creatable"
[ "$(version sdn)" = 1 ] || fail "a soft-deleted passphrase was overwritten"
bao kv undelete -mount=af -versions=1 relay-agent-iac/state-encryption-sdn >/dev/null
unchanged "the refusal"
bao kv metadata delete -mount=af relay-agent-iac/state-encryption-vm >/dev/null
refused "is missing and generation is closed" RELAY_AGENT_IAC_STATE_MAY_GENERATE=false
if bao kv get -mount=af relay-agent-iac/state-encryption-vm >/dev/null 2>&1; then fail "a passphrase was made anew"; fi
echo "5: a passphrase that is gone is not made anew, and one that is only deleted is not overwritten"

# ---- 6. absent
good RELAY_AGENT_IAC_STATE_MAY_GENERATE=true RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$UNTIL"
refused "absent mode deletes the state passphrases" RELAY_AGENT_IAC_PROVISION_MODE=absent
[ "$(passphrase sdn)" = "$P_SDN" ] || fail "the refusal removed something"
good RELAY_AGENT_IAC_PROVISION_MODE=absent RELAY_AGENT_IAC_ABSENT_CONFIRM=workspaces-destroyed
nothing_written 6
for role in $SDN $VM $GATE $AGENT $SIGNER $FLEET; do if bao read auth/kubernetes/role/$role >/dev/null 2>&1; then fail "role $role is still there"; fi; done
[ "$(bao kv list -mount=af -format=json | flat)" = '["estate/"]' ] || fail "a document is still there"
[ "$(public)" = "$PUB" ] || fail "a signing key went with the first confirm value"
before="$(bao read -format=json transit/keys/$FLEET_KEY | grep -v request_id)"
good RELAY_AGENT_IAC_PROVISION_MODE=absent RELAY_AGENT_IAC_ABSENT_CONFIRM=workspaces-destroyed-and-signing-key
if bao read transit/keys/$KEY >/dev/null 2>&1; then fail "the signing key $KEY is still there"; fi
good RELAY_AGENT_IAC_PROVISION_MODE=absent RELAY_AGENT_IAC_ABSENT_CONFIRM=workspaces-destroyed-and-signing-key # the Job's next run
grep -q "transit key $KEY is already gone" /tmp/run.$N || { cat /tmp/run.$N >&2; fail "run $N does not say that $KEY is gone"; }
[ "$(bao read -format=json transit/keys/$FLEET_KEY | grep -v request_id)" = "$before" ] || fail "the key of the agents' policy was touched"
echo "6: absent removes every login and document, and the key of the releases only when the confirm value names it; the next run finds it gone; the key of the agents' policy stays as it is"

# ---- A. the applier's own Job
if [ -f /w/proof.sh ]; then
  proof() { N=$((N + 1)); sh "$1" >/tmp/run.$N 2>&1; }
  DOC=tofu-controller/state-encryption
  sed 's/^MAY_GENERATE=.*/MAY_GENERATE=yes/' /w/proof.sh >/tmp/open.sh
  sed 's/^MAY_GENERATE=.*/MAY_GENERATE=no/' /w/proof.sh >/tmp/closed.sh
  cmp -s /tmp/open.sh /tmp/closed.sh && fail "the applier's script has no MAY_GENERATE of its own"
  proof /tmp/open.sh || { cat /tmp/run.$N >&2; fail "the applier's first run"; }
  made="$(bao kv get -mount=af -field=passphrase $DOC)"
  [ "${#made}" -ge 32 ] || fail "the applier's passphrase is short"
  if grep -qF "$made" /tmp/run.*; then fail "the applier's passphrase is in the log"; fi
  for again in /tmp/open.sh /tmp/closed.sh; do
    proof $again || { cat /tmp/run.$N >&2; fail "the applier's later run"; }
    [ "$(bao kv get -mount=af -field=passphrase $DOC)" = "$made" ] || fail "a later run changed the applier's passphrase"
  done
  login af-app-tofu-controller-state
  may "read the state passphrase" bao read af/data/$DOC
  denied "write it" bao write af/data/$DOC @/tmp/doc.json
  denied "read another document" bao read af/data/estate/other
  bao kv metadata delete -mount=af $DOC >/dev/null
  if proof /tmp/closed.sh; then fail "the applier's script made a passphrase anew after generation was closed"; fi
  if bao kv get -mount=af $DOC >/dev/null 2>&1; then fail "the applier's passphrase was made anew"; fi
  echo "A: the applier's own passphrase is made once, stays, and is not made anew once generation is closed"
fi
echo "driver: every scenario passed"
DRIVER

# One TokenReview, as the API server answers it: the account in /tmp/reviewed, when the request asks for the audience of its
# token (/tmp/audience), and otherwise nobody. OpenBao refuses an answer that names no audience.
cat >"$WORK/review.sh" <<'REVIEW'
n=0
while IFS= read -r line; do
  line="$(printf '%s' "$line" | tr -d '\r')"
  case "$line" in [Cc]ontent-[Ll]ength:*) n="${line#*: }" ;; '') break ;; esac
done
asked="$([ "$n" -gt 0 ] && head -c "$n")"
who="$(cat /tmp/reviewed)" aud="$(cat /tmp/audience)"
case "$asked" in
*"\"audiences\":[\"$aud\"]"*) ;;
*) aud="" ;;
esac
body="{\"apiVersion\":\"authentication.k8s.io/v1\",\"kind\":\"TokenReview\",\"status\":{\"authenticated\":true,\"audiences\":[\"$aud\"],\"user\":{\"username\":\"system:serviceaccount:$who\",\"uid\":\"uid-of-${who#*:}\",\"groups\":[\"system:serviceaccounts\"]}}}"
[ -n "$aud" ] || body='{"apiVersion":"authentication.k8s.io/v1","kind":"TokenReview","status":{"authenticated":false,"error":"token audiences are not the ones asked for"}}'
printf 'HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: %s\r\nConnection: close\r\n\r\n%s' "${#body}" "$body"
REVIEW

HOSTWORK="$(native "$WORK")"
if command -v cygpath >/dev/null 2>&1; then export MSYS_NO_PATHCONV=1; fi
chmod 755 "$WORK"
chmod 644 "$WORK"/*
timeout 1500 docker run --rm --name "${CONTAINER_NAME:-relay-agent-iac-provision-test-$$}" --network none --read-only --tmpfs /tmp \
  --user "$RUN_USER:$RUN_GROUP" --cap-drop ALL --security-opt no-new-privileges --cpus 2 --memory 1g --pids-limit 200 \
  --pull missing -v "$HOSTWORK:/w:ro" -e HOME=/tmp --entrypoint sh "$IMAGE" /w/driver.sh
echo "test-openbao-relay-agent-iac-provision: OK"
