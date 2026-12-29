#!/bin/bash
# The image signer's cosign stays offline (ADR 0051): with the flags signer.py and the publish_image.py it pins pass,
# cosign 3.1.3 reaches the registry and the vault only, never the Sigstore TUF repository, Rekor or Fulcio, which
# signer-network-policy.yaml does not allow (a dropped connection there would hang each call to its timeout).
#
# Needs docker and WORKBRICKS_GIT, a Workbricks clone holding signer.py's PIN commit. Not in CI (it pulls the cosign
# image from ghcr.io and runs four containers): an unsuspend check, re-run whenever PIN or the cosign image moves.
#
# One network namespace (container wb-offline-lab, on a user bridge, so DNS answers as the cluster's does) holds
# zot v2.1.24 at 127.0.0.1:5000, an OpenBao 2.6.6 dev server at 127.0.0.1:8200 (its throwaway dev root token, transit
# key workbricks-c1-image) and the signer's python image with the cosign binary of the CronJob's init container. A
# NET_ADMIN sidecar drops every outbound packet but loopback, as the policy does, and counts the signer user's (65532)
# DNS queries and dropped packets per step. Each step must show none of either and succeed:
#   1. PIN's publish_image.py `sign` launched as signer.py launches it, with signer.py's PUBLISH_REGISTRY (here the
#      lab's registry): the registry and label checks, cosign sign, attest, verify, verify-attestation. Its vault token
#      allows 50 uses; the uses it spent must be signer.py's USES_PER_UNIT (the measure the role's token_num_uses
#      rests on, re-taken on every run);
#   2. signer.py's signed(): cosign verify and verify-attestation with its flags and cosign_env().
# Two controls must show an attempt (so the counters see one): cosign verify without --insecure-ignore-tlog, and
# cosign sign with cosign 3's defaults (bundle format, TUF-provided signing config).
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
REL=$ROOT/kubernetes/apps/infrastructure/workbricks-release
: "${WORKBRICKS_GIT:?set WORKBRICKS_GIT to a Workbricks clone holding the PIN commit of signer.py}"
image() { grep -o "registry.chifor.me/$1[^ ]*@sha256:[0-9a-f]*" "$REL/signer-cronjob.yaml" | head -1; }
PY=$(image library/python)
COSIGN_IMG=${COSIGN_IMAGE:-$(image sigstore/cosign/cosign | sed 's|^registry.chifor.me/|ghcr.io/|; s|:[^@]*@|@|')}
ZOT=ghcr.io/project-zot/zot-linux-amd64:v2.1.24
BAO=quay.io/openbao/openbao:2.6.6
# A pinned subnet in 10.251.x.0/24, this repo's range for throwaway docker networks, never docker's default pool: on
# a host whose pool is used up, docker takes 192.168.x.0/20, which overlaps the LAN (and so the registry at
# 192.168.0.36). 151 is used by no other script here; WB_OFFLINE_SUBNET picks another 10.251.x.0/24 on a host where
# something else already holds it. Nothing else here names an address: the containers share the lab's namespace.
SUBNET=${WB_OFFLINE_SUBNET:-10.251.151.0/24}
[[ $SUBNET =~ ^10\.251\.([0-9]{1,3})\.0/24$ ]] && (( BASH_REMATCH[1] <= 255 )) ||
  { echo "FAIL: WB_OFFLINE_SUBNET must be a 10.251.x.0/24, not $SUBNET"; exit 2; }
# The names carry the subnet's third octet, so a run on another subnet never removes this script's run on .151.
X=${BASH_REMATCH[1]}
LAB=wb-offline-lab-$X NET=wb-offline-net-$X FW=wb-offline-fw-$X BAOC=wb-offline-bao-$X ZOTC=wb-offline-zot-$X
down() { docker rm -fv $FW $BAOC $ZOTC $LAB >/dev/null 2>&1; docker network rm $NET >/dev/null 2>&1; }
down; D=$(mktemp -d); mkdir -p "$D/bin" "$D/wb"
trap 'down; rm -rf "$D"' EXIT
docker pull -q "$COSIGN_IMG" >/dev/null && cid=$(docker create "$COSIGN_IMG") && docker cp -q "$cid:/ko-app/cosign" "$D/bin/cosign" \
  && docker rm "$cid" >/dev/null || { echo "FAIL: cannot extract cosign from $COSIGN_IMG"; exit 1; }
python3 -c "import importlib.util as u; s=u.spec_from_file_location('s','$REL/signer.py'); m=u.module_from_spec(s); s.loader.exec_module(m); print(m.PIN['commit']); [print(f, h) for f, h in m.PIN['files'].items()]" > "$D/pin"
USES_PER_UNIT=$(python3 -c "import importlib.util as u; s=u.spec_from_file_location('s','$REL/signer.py'); m=u.module_from_spec(s); s.loader.exec_module(m); print(m.USES_PER_UNIT)")
while read -r f h; do
  mkdir -p "$D/wb/$(dirname "$f")"; git -C "$WORKBRICKS_GIT" show "$(head -1 "$D/pin"):$f" > "$D/wb/$f"
  [ "$(sha256sum < "$D/wb/$f" | cut -d' ' -f1)" = "$h" ] || { echo "FAIL: $f is not PIN's"; exit 1; }
done < <(tail -n +2 "$D/pin")
cat > "$D/zot.json" <<'EOF'
{"distSpecVersion": "1.1.1", "storage": {"rootDirectory": "/tmp/zot", "gc": false, "dedupe": false},
 "http": {"address": "127.0.0.1", "port": "5000"}, "log": {"level": "warn"}}
EOF
cat > "$D/push.py" <<'EOF'
import gzip, hashlib, io, json, sys, tarfile, urllib.request
reg, repo = "127.0.0.1:5000", "workbricks/sandbox"
# The build manifest's hash as the label build-push gives a release image (publish_image.py MANIFEST_LABEL): `sign`
# refuses an image whose config lacks it.
label = "sha256:" + hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest()
def blob(data):
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    loc = urllib.request.urlopen(urllib.request.Request(f"http://{reg}/v2/{repo}/blobs/uploads/", b"", method="POST")).headers["Location"]
    loc = f"http://{reg}{loc}" if loc.startswith("/") else loc
    urllib.request.urlopen(urllib.request.Request(f"{loc}{'&' if '?' in loc else '?'}digest={digest}", data, method="PUT"))
    return digest
raw = io.BytesIO()
with tarfile.open(fileobj=raw, mode="w") as t:
    info = tarfile.TarInfo("x"); info.size = 1; t.addfile(info, io.BytesIO(b"x"))
tar = raw.getvalue(); layer = gzip.compress(tar, mtime=0)
config = json.dumps({"architecture": "amd64", "os": "linux", "config": {"Labels": {"org.workbricks.build-manifest": label}},
                     "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(tar).hexdigest()]}}).encode()
m = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": blob(config), "size": len(config)},
                "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": blob(layer), "size": len(layer)}]}).encode()
urllib.request.urlopen(urllib.request.Request(f"http://{reg}/v2/{repo}/manifests/t", m, method="PUT",
                                              headers={"Content-Type": "application/vnd.oci.image.manifest.v1+json"}))
print(f"{reg}/{repo}@sha256:" + hashlib.sha256(m).hexdigest())
EOF
cat > "$D/drive.py" <<'EOF'
import importlib.util, os, subprocess, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("signer", "/signer/signer.py"); s = importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
ref, sha, manifest = sys.argv[2], sys.argv[3], "/work/manifest.json"
if sys.argv[1] == "verify":
    ok = s.signed("/in/bin/cosign", ref, sha, Path(manifest).read_bytes(), [Path("/work/k.pub")])
else:
    # As sign_plan: its environment plus the token, the transit key's name and PUBLISH_REGISTRY (the lab's registry).
    env = {**os.environ, "VAULT_TOKEN": Path("/work/sign-token").read_text().strip(),
           "PUBLISH_REGISTRY": ref.rpartition("@")[0].rpartition("/")[0]}
    p = subprocess.run(s.pinned_argv(Path("/in/wb/scripts/publish_image.py"), "sign", ref, manifest, sha, "run=1",
                                     "ref=refs/heads/main"), env=env, capture_output=True, timeout=300)
    sys.stderr.write(p.stderr.decode()[-2000:])
    ok = p.returncode == 0 and p.stdout.decode().strip() == ref
print(sys.argv[1], "->", ok)
sys.exit(0 if ok else 1)
EOF
chmod -R a+rX "$D"   # mktemp made it 0700; the lab runs as 65532
docker network create --subnet "$SUBNET" $NET >/dev/null || { echo "FAIL: cannot create $NET on $SUBNET"; exit 1; }
docker run -d --name $LAB --network $NET --tmpfs /work:uid=65532,gid=65532,mode=0700 -v "$D:/in:ro" \
  -v "$REL/signer.py:/signer/signer.py:ro" --entrypoint sleep "$PY" infinity >/dev/null
docker run -d --name $ZOTC --network container:$LAB -v "$D/zot.json:/etc/zot/config.json:ro" "$ZOT" >/dev/null
docker run -d --name $BAOC --network container:$LAB --cap-add IPC_LOCK -e BAO_DEV_ROOT_TOKEN_ID=root "$BAO" >/dev/null
docker run -d --name $FW --network container:$LAB --cap-add NET_ADMIN --entrypoint sleep alpine:3.20 infinity >/dev/null
fw() { docker exec $FW "$@"; }
fw apk add -q iptables ip6tables >/dev/null || { echo "FAIL: no iptables in the sidecar"; exit 1; }
fw iptables -A OUTPUT -d 127.0.0.11 -m owner --uid-owner 65532 -j ACCEPT   # the signer user's DNS queries
fw iptables -A OUTPUT -o lo -j ACCEPT                                        # the registry and the vault
fw iptables -A OUTPUT -m owner --uid-owner 65532 -j DROP                     # the signer user's other packets
fw iptables -A OUTPUT -j DROP
fw ip6tables -A OUTPUT -o lo -j ACCEPT && fw ip6tables -A OUTPUT -j DROP
sleep 3
bao() { docker exec -e BAO_ADDR=http://127.0.0.1:8200 -e BAO_TOKEN=root $BAOC bao "$@"; }
bao secrets enable transit >/dev/null && bao write -f transit/keys/workbricks-c1-image type=ecdsa-p256 >/dev/null
bao read -format=json transit/keys/workbricks-c1-image | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["keys"]["1"]["public_key"])' \
  | docker exec -i -u 65532 $LAB sh -c 'cat > /work/k.pub'
lab() { docker exec -u 65532 -e HOME=/work -e TMPDIR=/work -e TUF_ROOT=/work/tuf-empty -e PYTHONDONTWRITEBYTECODE=1 \
  -e PATH=/in/bin:/usr/local/bin:/usr/bin:/bin -e VAULT_ADDR=http://127.0.0.1:8200 -e VAULT_TOKEN=root \
  -e PUBLISH_TRANSIT_KEY=workbricks-c1-image $LAB "$@"; }
SHA=$(printf 'a%.0s' {1..40})
lab sh -c "printf '%s' '{\"build_revision\":\"$SHA\",\"set\":\"base\"}' > /work/manifest.json"
REF=$(lab python3 -I /in/push.py /work/manifest.json) || { echo "FAIL: cannot push the test image"; exit 1; }
# The sign step's token: a child of the dev root token allowing 50 uses; its accessor reads what is left afterwards.
bao token create -use-limit=50 -format=json > "$D/sign-token.json" || { echo "FAIL: cannot mint the sign step's token"; exit 1; }
python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["auth"]["client_token"])' "$D/sign-token.json" \
  | docker exec -i -u 65532 $LAB sh -c 'umask 077; cat > /work/sign-token'
ACCESSOR=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["auth"]["accessor"])' "$D/sign-token.json")
echo "cosign $(docker run --rm --network none -v "$D/bin:/b:ro" --entrypoint /b/cosign "$PY" version 2>&1 | awk '/GitVersion/{print $2}') from $COSIGN_IMG; PIN $(head -1 "$D/pin"); image $REF"
failed=0
step() {  # step <offline|control> <name> <cmd...>
  local kind=$1 name=$2; shift 2
  fw iptables -Z OUTPUT; fw ip6tables -Z OUTPUT; local t0=$SECONDS
  "$@" > "$D/out" 2>&1; local rc=$?
  local c=($(fw iptables -L OUTPUT -n -v -x | awk 'NR>2{print $1}')) v6=$(fw ip6tables -L OUTPUT -n -v -x | awk 'NR==4{print $1}')
  local verdict=PASS
  if [ "$kind" = offline ]; then [ "$rc" = 0 ] && [ "${c[0]}${c[2]}${c[3]}$v6" = 0000 ] || verdict=FAIL
  else [ "${c[2]}" -gt 0 ] || verdict=FAIL; fi
  [ $verdict = PASS ] || failed=1
  printf '%s %-8s %-62s exit %-3s %3ss  dns %s  dropped %s (others %s, v6 %s)\n' $verdict "$kind" "$name" "$rc" \
    $((SECONDS - t0)) "${c[0]}" "${c[2]}" "${c[3]}" "$v6"
  [ $verdict = PASS ] || tail -n 5 "$D/out" | sed 's/^/    | /'
}
CO=/in/bin/cosign
step offline "publish_image.py sign (sign, attest, verify, verify-attestation)" lab python3 -I /in/drive.py sign "$REF" "$SHA"
left=$(bao token lookup -format=json -accessor "$ACCESSOR" | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["num_uses"])')
used=$(( 50 - left ))
if [ "$used" = "$USES_PER_UNIT" ]; then echo "PASS vault    one unit's sign used $used token uses (signer.py USES_PER_UNIT $USES_PER_UNIT)"
else echo "FAIL vault    one unit's sign used $used token uses, signer.py's USES_PER_UNIT is $USES_PER_UNIT"; failed=1; fi
step offline "signer.py signed() (verify, verify-attestation)" lab python3 -I /in/drive.py verify "$REF" "$SHA"
step control "cosign verify without --insecure-ignore-tlog" lab timeout 30 $CO verify --key /work/k.pub "$REF"
step control "cosign sign with cosign 3's defaults" lab timeout 30 $CO sign -y --key hashivault://workbricks-c1-image "$REF"
[ $failed = 0 ] && echo "OK: cosign reached only the registry and the vault" || echo "FAILED"
exit $failed
