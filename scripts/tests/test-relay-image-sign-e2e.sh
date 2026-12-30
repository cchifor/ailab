#!/bin/bash
# End-to-end test of Relay release image signing (docs/runbooks/relay-image-signing.md) with the REAL pieces:
#   * a real `bao server -dev` under the OpenBao Job image, configured by the provision Job's OWN script
#     (kubernetes/apps/infrastructure/security/openbao/relay-image-signing-provision-job.yaml): the two keys, the
#     sign-only policy and the token role -- so this proves that policy is enough for real cosign, and no more;
#   * a throwaway OCI registry holding one small image under every signed repository name (v0.17's three, v0.18's
#     relay/worker-runtime-pi, v0.31's relay/vm-agent and relay/vm-agent-install), and an artifact that is no image
#     under v0.30's relay/vm-guest;
#   * the signer container exactly as scripts/relay-image-sign.py builds it (cosign pinned by digest on the pinned
#     python base) running scripts/relay-image-sign-driver.py, with the request on stdin.
# Scenarios:
#   1. a fresh token from the role signs v0.17's three; each verifies anonymously with the active key and the three
#      annotations, not with the standby key; the legacy `sha256-<digest>.sig` tag exists in each repository, and
#      relay/worker-runtime-pi (not in v0.17's set) is left unsigned.
#   2. a re-run signs nothing (verify-first): every image is "already-signed".
#   3. a different version is NOT accepted by verify-first (the annotations bind it), so it signs again.
#   4. a token without the signer policy cannot sign: sign-failed, ok=false, exit non-zero.
#   5. a request naming another repository, or v0.18's image under a v0.17 version, is refused before any cosign call.
#   6. a v0.18.0 request signs the four, relay/worker-runtime-pi last; a v0.18.0 request without it, and a line with
#      no entry (v0.99.0, never listed), are refused.
#   7. a v0.30.0 request that offers relay/vm-agent and relay/vm-agent-install as well is refused, and nothing is
#      signed; one with the five signs them, relay/vm-guest last: cosign signs and verifies a manifest that is no image.
#   8. a v0.31.0 request signs the seven: the four, then relay/vm-agent, relay/vm-agent-install and relay/vm-guest.
#   9. the HOST-side gates of a real --execute, run against this real OpenBao: relay-image-sign.py's own
#      mint_signing_token() (mint through the role, lookup-accessor shape: signer policy only, orphan, non-renewable,
#      <= 15 min) and vault_public_keys() with the MINTED token (both keys, ecdsa-p256, not exportable), then
#      revoke-self; and a token that fails the shape check is revoked by accessor.
# Requires docker. Exit non-zero on the first broken expectation.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SIGN="$REPO_ROOT/scripts/relay-image-sign.py"
JOB="$REPO_ROOT/kubernetes/apps/infrastructure/security/openbao/relay-image-signing-provision-job.yaml"
PY=python3; command -v python3 >/dev/null 2>&1 || PY=python
if command -v cygpath >/dev/null 2>&1; then export MSYS_NO_PATHCONV=1; HOSTPATH() { cygpath -m "$1"; }; else HOSTPATH() { echo "$1"; }; fi

const() { sed -n "s/^$1 = \"\(.*\)\"$/\1/p" "$SIGN"; }
COSIGN_IMAGE="$(const COSIGN_IMAGE)"; BASE_IMAGE="$(const BASE_IMAGE)"
BAO_IMAGE="$(sed -n 's/^ *image: *\(quay.io\/openbao\/openbao:[^ ]*\).*/\1/p' "$JOB" | head -1)"
REGISTRY_IMAGE="registry:2.8.3@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
for v in COSIGN_IMAGE BASE_IMAGE BAO_IMAGE; do [ -n "${!v}" ] || { echo "cannot read $v" >&2; exit 1; }; done

ID="rsign-$$-$RANDOM"; NET="$ID-net"; BAO="$ID-bao"; REG="$ID-reg"; SIGNER="relay-image-signer-test:$ID"
WORK="$(mktemp -d)"
cleanup() { docker rm -f "$BAO" "$REG" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true
  docker image rm "$SIGNER" >/dev/null 2>&1 || true; rm -rf "$WORK"; }
trap cleanup EXIT
fail() { echo "FAIL: $*" >&2; exit 1; }

"$PY" - "$(HOSTPATH "$JOB")" "$(HOSTPATH "$WORK")/provision.sh" <<'PYX'
import sys, yaml
docs = [d for d in yaml.safe_load_all(open(sys.argv[1], encoding="utf-8")) if d]
cm = next(d for d in docs if d.get("kind") == "ConfigMap")
open(sys.argv[2], "w", encoding="utf-8", newline="\n").write(cm["data"]["provision.sh"])
PYX
chmod 755 "$WORK"; chmod 644 "$WORK/provision.sh"

docker network create "$NET" >/dev/null
docker run -d --name "$BAO" --network "$NET" -u 100:1000 -e HOME=/tmp -v "$(HOSTPATH "$WORK"):/w:ro" --entrypoint bao \
  "$BAO_IMAGE" server -dev -dev-root-token-id=root -dev-listen-address=0.0.0.0:8200 >/dev/null
docker run -d --name "$REG" --network "$NET" "$REGISTRY_IMAGE" >/dev/null
bx() { docker exec -e BAO_ADDR=http://127.0.0.1:8200 -e BAO_TOKEN=root "$BAO" "$@"; }
i=0; until bx bao status >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 50 ] || fail "bao did not start"; sleep 0.2; done
bx bao secrets enable transit >/dev/null   # the Workbricks Job's mount, as in the estate
bx sh /w/provision.sh >"$WORK/provision.log" 2>&1 || { cat "$WORK/provision.log" >&2; fail "provision script"; }

# The signer image, built as relay-image-sign.py builds it.
printf 'FROM %s AS cosign
FROM %s
COPY --from=cosign /ko-app/cosign /usr/local/bin/cosign
' "$COSIGN_IMAGE" "$BASE_IMAGE"   | docker build -q -t "$SIGNER" - >/dev/null

# The per-line sets come from the planner itself (SIGNED_REPOS_BY_LINE), so this test holds no copy of the table.
lines() { "$PY" - "$(HOSTPATH "$SIGN")" "$@" <<'PYX'
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("ris", sys.argv[1])
ris = importlib.util.module_from_spec(spec); spec.loader.exec_module(ris)
table = ris.SIGNED_REPOS_BY_LINE
if sys.argv[2] == "union":
    out = []
    for line in sorted(table):
        out += [r for r in table[line] if r not in out]
    print(" ".join(out))
else:  # <version>: that line's set, or (for a line with no entry) the newest line's, to prove the driver refuses it
    m = ris.TAG_RE.fullmatch(sys.argv[2])
    key = (int(m.group(1)), int(m.group(2)))
    print(json.dumps(list(table.get(key, table[max(table)]))))
PYX
}
SIGNED_UNION="$(lines union)"
[ -n "$SIGNED_UNION" ] || fail "cannot read SIGNED_REPOS_BY_LINE from the planner"

# One minimal OCI image under every signed name (relay/vm-guest: an artifact of the release's shape), pushed from
# inside the test network (no docker push, no image outside the pinned set).
# shellcheck disable=SC2086  # SIGNED_UNION is a space-separated list of repository names
DIGESTS="$(docker run --rm --network "$NET" --mount "type=bind,source=$(HOSTPATH "$REPO_ROOT/scripts/tests/relay_image_sign_push_fixture.py"),target=/f.py,readonly"   "$SIGNER" python3 -I /f.py "$REG:5000" $SIGNED_UNION)"
digest_of() { printf '%s\n' "$DIGESTS" | sed -n "s|^relay/$1 ||p"; }
DIGEST="$(digest_of worker-runtime)"; GUEST_DIGEST="$(digest_of vm-guest)"
for d in "$DIGEST" "$GUEST_DIGEST"; do [[ "$d" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "no digest for a test manifest: $DIGESTS"; done
[ "$DIGEST" != "$GUEST_DIGEST" ] || fail "relay/vm-guest got the image instead of the artifact"
tags() { docker run --rm --network "$NET" "$SIGNER" python3 -I -c "import urllib.request,sys; print(urllib.request.urlopen('http://$REG:5000/v2/relay/$1/tags/list').read().decode())"; }
nosig() { # <repo name> <failure message>: the repository's tag list was read AND holds no .sig tag
  local listed
  listed="$(tags "$1")" || fail "cannot list relay/$1's tags"
  printf '%s' "$listed" | "$PY" -c 'import json, sys; d = json.load(sys.stdin); assert isinstance(d.get("tags"), list), d; sys.exit(1 if any(t.endswith(".sig") for t in d["tags"]) else 0)' || fail "$2"
}

pem() { bx bao read -format=json "transit/keys/$1" | "$PY" -c 'import json,sys; d=json.load(sys.stdin)["data"]; print(d["keys"][str(d["latest_version"])]["public_key"], end="")'; }
ACTIVE_PEM="$(pem relay-image-signing)"; STANDBY_PEM="$(pem relay-image-signing-standby)"
mint() { bx bao write -field=token auth/token/create/relay-image-signer ttl=15m; }
COMMIT=0123456789abcdef0123456789abcdef01234567
request() { # <token> <version> [another repo in place of the first | +pi to append v0.18's image | -pi to drop it |
  # +agents to put v0.31's two before the last]
  TOKEN="$1" VERSION="$2" EXTRA="${3:-}" A="$ACTIVE_PEM" S="$STANDBY_PEM" D="$DIGESTS" C="$COMMIT" R="$REG:5000" \
    REPOS="$(lines "$2")" "$PY" -c '
import json, os
repos = json.loads(os.environ["REPOS"])   # the set of the version line, read from the planner
extra = os.environ["EXTRA"]
if extra == "+pi":
    repos.append("relay/worker-runtime-pi")
elif extra == "-pi":
    repos.remove("relay/worker-runtime-pi")
elif extra == "+agents":
    repos[-1:-1] = ["relay/vm-agent", "relay/vm-agent-install"]
digests = dict(line.split() for line in os.environ["D"].splitlines())
images = [{"repo": r, "digest": digests[r]} for r in repos]
if extra and extra not in ("+pi", "-pi", "+agents"):
    images[0]["repo"] = extra
print(json.dumps({"vaultToken": os.environ["TOKEN"], "registry": os.environ["R"], "registryUser": "relay-signer",
                  "registryPassword": "unused-by-the-test-registry", "version": os.environ["VERSION"],
                  "commit": os.environ["C"], "images": images,
                  "keys": {"active": os.environ["A"], "standby": os.environ["S"]}, "insecureRegistry": True}))'
}
sign() { # <request json> -> result line on stdout; exit code of the container in $RC
  set +e
  OUT="$(printf '%s' "$1" | docker run -i --rm --network "$NET" --read-only --user 65532:65532 \
    --tmpfs /run/signer:rw,nosuid,nodev,noexec,size=16m,mode=1777 --cap-drop ALL --security-opt no-new-privileges \
    --ulimit core=0 --mount "type=bind,source=$(HOSTPATH "$REPO_ROOT/scripts/relay-image-sign-driver.py"),target=/signer/driver.py,readonly" \
    -e "VAULT_ADDR=http://$BAO:8200" -e TRANSIT_SECRET_ENGINE_PATH=transit "$SIGNER" python3 -I /signer/driver.py 2>"$WORK/err")"
  RC=$?
  set -e
}
field() { printf '%s' "$OUT" | "$PY" -c "import json,sys; d=json.loads(sys.stdin.read().strip().splitlines()[-1]); print($1)"; }

# 1. sign v0.17's three
sign "$(request "$(mint)" v0.17.0)"
[ "$RC" = 0 ] || { echo "$OUT"; cat "$WORK/err" >&2; fail "first signing run exited $RC"; }
[ "$(field '[i["action"] for i in d["images"]]')" = "['signed', 'signed', 'signed']" ] || { echo "$OUT"; fail "not all signed"; }
[ "$(field 'all(i["activeVerifies"] for i in d["images"])')" = True ] || fail "an image does not verify with the active key"
[ "$(field 'any(i["standbyVerifies"] for i in d["images"])')" = False ] || fail "an image verifies with the standby key"
for r in worker-runtime infrastructure-agent egress-proxy; do
  tags "$r" | grep -q "\"sha256-${DIGEST#sha256:}.sig\"" || fail "no legacy .sig tag in relay/$r"
done
nosig worker-runtime-pi "a v0.17 run signed relay/worker-runtime-pi"
( nosig worker-runtime "expected" ) 2>/dev/null && fail "nosig did not see relay/worker-runtime's .sig tag"
echo "1: signed v0.17's three through Transit with the sign-only token; active verifies, standby does not; .sig tags present; the Pi runtime untouched"

# 2. idempotent
sign "$(request "$(mint)" v0.17.0)"
[ "$RC" = 0 ] && [ "$(field '[i["action"] for i in d["images"]]')" = "['already-signed', 'already-signed', 'already-signed']" ] \
  || { echo "$OUT"; fail "a re-run signed again"; }
echo "2: re-run: verify-first skips every image"

# 3. the annotations bind the version
sign "$(request "$(mint)" v0.17.1)"
[ "$RC" = 0 ] && [ "$(field '[i["action"] for i in d["images"]]')" = "['signed', 'signed', 'signed']" ] \
  || { echo "$OUT"; fail "a signature for v0.17.0 was accepted for v0.17.1"; }
echo "3: another version is not covered by the existing signatures"

# 4. a token without the signer policy cannot sign
NOPE="$(bx bao token create -policy=default -field=token)"
sign "$(request "$NOPE" v0.17.2)"
[ "$RC" != 0 ] && [ "$(field 'd["ok"]')" = False ] && [ "$(field '[i["action"] for i in d["images"]]')" = "['sign-failed', 'sign-failed', 'sign-failed']" ] \
  || { echo "$OUT"; fail "a token without the signer policy signed"; }
echo "4: a token without the policy: sign-failed, ok=false"

# 5. another repository is refused before cosign runs
sign "$(request "$(mint)" v0.17.0 relay/relay)"
[ "$RC" != 0 ] && [ "$(field 'd["error"]')" = "images must name exactly the signed repositories of v0.17.0's line, in order" ] || { echo "$OUT"; fail "another repository was accepted"; }
sign "$(request "$(mint)" v0.17.0 +pi)"
[ "$RC" != 0 ] && [ "$(field 'd["error"]')" = "images must name exactly the signed repositories of v0.17.0's line, in order" ] || { echo "$OUT"; fail "v0.18's image was accepted under v0.17"; }
nosig worker-runtime-pi "a refused request signed relay/worker-runtime-pi"
echo "5: a request naming another repository, or the Pi runtime under v0.17, is refused"

# 6. the v0.18 line: four images, the Pi runtime last; without it, or on an unlisted line, refused
sign "$(request "$(mint)" v0.18.0)"
[ "$RC" = 0 ] && [ "$(field '[i["repo"] for i in d["images"]][-1]')" = relay/worker-runtime-pi ] \
  && [ "$(field '[i["action"] for i in d["images"]]')" = "['signed', 'signed', 'signed', 'signed']" ] \
  && [ "$(field 'all(i["activeVerifies"] for i in d["images"])')" = True ] || { echo "$OUT"; cat "$WORK/err" >&2; fail "v0.18.0 did not sign the four"; }
tags worker-runtime-pi | grep -q "\"sha256-${DIGEST#sha256:}.sig\"" || fail "no legacy .sig tag in relay/worker-runtime-pi"
sign "$(request "$(mint)" v0.18.1 -pi)"
[ "$RC" != 0 ] && [ "$(field 'd["error"]')" = "images must name exactly the signed repositories of v0.18.1's line, in order" ] || { echo "$OUT"; fail "a v0.18 request without the Pi runtime was accepted"; }
sign "$(request "$(mint)" v0.99.0)"
[ "$RC" != 0 ] && [ "$(field 'd["error"]')" = "release line of v0.99.0 has no signed image set" ] || { echo "$OUT"; fail "an unlisted line was accepted"; }
echo "6: v0.18.0 signs the four, the Pi runtime last; v0.18 without it and the never-listed v0.99 line are refused"

# 7. the v0.30 line: five, the guest artifact last. It is one OCI manifest, but no image. v0.31's two are refused there.
sign "$(request "$(mint)" v0.30.0 +agents)"
[ "$RC" != 0 ] && [ "$(field 'd["error"]')" = "images must name exactly the signed repositories of v0.30.0's line, in order" ] || { echo "$OUT"; fail "v0.31's two images were accepted under v0.30"; }
for r in vm-guest vm-agent vm-agent-install; do nosig "$r" "an earlier line or the refused v0.30 request signed relay/$r"; done
sign "$(request "$(mint)" v0.30.0)"
[ "$RC" = 0 ] && [ "$(field '[i["repo"] for i in d["images"]][-1]')" = relay/vm-guest ] \
  && [ "$(field '[i["action"] for i in d["images"]]')" = "['signed', 'signed', 'signed', 'signed', 'signed']" ] \
  && [ "$(field 'all(i["activeVerifies"] for i in d["images"])')" = True ] \
  && [ "$(field 'any(i["standbyVerifies"] for i in d["images"])')" = False ] || { echo "$OUT"; cat "$WORK/err" >&2; fail "v0.30.0 did not sign the five"; }
tags vm-guest | grep -q "\"sha256-${GUEST_DIGEST#sha256:}.sig\"" || fail "no legacy .sig tag in relay/vm-guest"
for r in vm-agent vm-agent-install; do nosig "$r" "a v0.30 run signed relay/$r"; done
echo "7: v0.30.0 signs the five, the guest artifact last; a manifest that is no image signs and verifies; with v0.31's two it is refused and signs nothing"

# 8. the v0.31 line: seven, the agent of a VM site and its installer before the guest artifact
sign "$(request "$(mint)" v0.31.0)"
[ "$RC" = 0 ] && [ "$(field '[i["repo"] for i in d["images"]][-3:]')" = "['relay/vm-agent', 'relay/vm-agent-install', 'relay/vm-guest']" ] \
  && [ "$(field '[i["action"] for i in d["images"]] == ["signed"] * 7')" = True ] \
  && [ "$(field 'all(i["activeVerifies"] for i in d["images"])')" = True ] \
  && [ "$(field 'any(i["standbyVerifies"] for i in d["images"])')" = False ] || { echo "$OUT"; cat "$WORK/err" >&2; fail "v0.31.0 did not sign the seven"; }
for r in vm-agent vm-agent-install; do
  tags "$r" | grep -q "\"sha256-${DIGEST#sha256:}.sig\"" || fail "no legacy .sig tag in relay/$r"
done
echo "8: v0.31.0 signs the seven, the agent of a VM site and its installer before the guest artifact"

# 9. the host-side gates against this OpenBao, with the script's own functions (only the transport is swapped:
# plain HTTP to the dev server instead of the pinned-IP TLS connection).
docker run --rm --network "$NET" --mount "type=bind,source=$(HOSTPATH "$REPO_ROOT/scripts"),target=/s,readonly" \
  -e "BAO=http://$BAO:8200" "$SIGNER" python3 -I -c '
import importlib.util, json, os, sys, urllib.request
spec = importlib.util.spec_from_file_location("ris", "/s/relay-image-sign.py")
ris = importlib.util.module_from_spec(spec); spec.loader.exec_module(ris)
def call(method, path, token, body=None, ip=""):
    req = urllib.request.Request(os.environ["BAO"] + "/v1/" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-Vault-Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise ris.Refused(f"OpenBao {method} {path} answered {e.code}")
ris.openbao_call = call
ris.breakglass_token = lambda: "root"
token, accessor = ris.mint_signing_token("dev")
keys = ris.vault_public_keys(token, "dev")
assert set(keys) == {"active", "standby"} and keys["active"] != keys["standby"], keys
call("POST", "auth/token/revoke-self", token)
try:
    call("POST", "auth/token/lookup-accessor", "root", {"accessor": accessor})
    sys.exit("the token survived revoke-self")
except ris.Refused:
    pass
# A role that hands out the default policy too must be refused AND the token revoked. Scenarios 1-5 left their own
# tokens alive (they expire); only the accessors this attempt creates must be gone afterwards.
before = set(call("LIST", "auth/token/accessors", "root")["data"]["keys"])
call("POST", "auth/token/roles/relay-image-signer", "root", {"token_no_default_policy": False})
try:
    ris.mint_signing_token("dev")
    sys.exit("a token carrying default was accepted")
except ris.Refused:
    pass
new = set(call("LIST", "auth/token/accessors", "root")["data"]["keys"]) - before
assert new == set(), f"the rejected token is still live: {sorted(new)}"
print("host gates OK")
' || fail "the host-side gates refused the real role/policy, or kept a rejected token"
echo "9: host-side mint + shape check + public-key read with the minted token pass on the real OpenBao; a rejected token is revoked"
echo "test-relay-image-sign-e2e: OK (real Transit policy + cosign v2.6.5 + registry: sign, verify, idempotence, annotation binding, denial, per-line repository sets)"
