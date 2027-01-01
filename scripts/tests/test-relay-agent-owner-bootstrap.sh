#!/usr/bin/env bash
# Behaviour of scripts/relay-agent-owner-bootstrap.sh (relay VM-per-agent provider, relay issue 1051), with no
# Proxmox host, no OpenBao, no root and no network beyond 127.0.0.1:
#
#   bash scripts/tests/test-relay-agent-owner-bootstrap.sh
#
# Stand-ins: pveum, pvesm, pvesh, pvecm, the LVM tools, ip, nft, iptables-save, apt-get, dpkg-query, systemctl, mkfs.ext4 and
# ansible-playbook record their arguments and their environment; `hostname` says ai-node3; curl stands for the edge, which
# only the end of `host` asks; qm and pct are tripwires (the script must never call them). The test ABORTS unless bash
# resolves every one of them to the stand-in. The host's answers are JSON files written by
# scripts/tests/test_relay_agent_owner_bootstrap.py from a complete SAMPLE identity (test-only values, not the
# estate's). OpenBao is a small HTTPS server on 127.0.0.1 with a throwaway CA made here by openssl: the script
# has no insecure mode, so the stand-in has a real certificate.
#
# Two canaries: the stand-in pveum answers every new token with one known secret, and the OpenBao token given
# on stdin is another. The secret may appear in exactly one place, the body the fake OpenBao received; the
# OpenBao token in exactly one, the request header. Every recorded argv, every recorded environment, and
# everything the script printed is searched for both.
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
script="$repo/scripts/relay-agent-owner-bootstrap.sh"
work="$(mktemp -d)"
server_pid=""
cleanup() {
  if [ -n "$server_pid" ]; then kill "$server_pid" 2>/dev/null; fi
  rm -rf "$work"
}
trap cleanup EXIT

abort() {
  echo "ABORT: $*" >&2
  exit 99
}

PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import json, ssl, yaml' >/dev/null 2>&1; then PY=$c; break; fi
done
[ -n "$PY" ] || abort "no python3 with PyYAML"
command -v openssl >/dev/null 2>&1 || abort "no openssl (the fake OpenBao needs a certificate)"

PVE_CANARY="0a1b2c3d-1111-2222-3333-444455556666"
BAO_CANARY="hvs.CANARYbootstrapTOKEN0123456789" # what OpenBao gives for the token of the bootstrap's ServiceAccount
KEY_CANARY="hvs.CANARYkeyREADtoken0123456789" # and for that of the account that reads the release key
CLUSTER_CANARY="eyJhbGciOiJSUzI1NiJ9.CANARYclusterCLAIMS0123456789abcdefghijklmnop.CANARYclusterSIGNATURE0123456789abcdefghijk"
FORGE_CANARY="CANARYforgeTOKEN0123456789abcdef0123456789"

# ---- the stand-ins ---------------------------------------------------------------------------------------------------
stubs="$work/stubs"
mkdir -p "$stubs" "$work/tmp"

cat >"$stubs/_record" <<'STUB'
# sourced by every stand-in: one line per call (name, then each argument quoted), and the environment it saw. Few programs:
# the stand-ins are called some thousand times
{
  printf '%s' "${0##*/}"
  for arg in "$@"; do printf ' %s' "$arg"; done
  printf '\n'
} >>"$STUB_LOG/calls"
{
  echo "== ${0##*/} $*"
  env
} >>"$STUB_LOG/env"
[ ! -e /proc/self/fd/9 ] || echo "${0##*/} $*" >>"$STUB_LOG/has-the-lock"
answer() { # the canned JSON for these arguments, from the host directory in force
  local dir=$STUB_HOST key
  if [ -e "$STUB_LOG/minted" ] && [ -n "${STUB_HOST_AFTER:-}" ]; then dir=$STUB_HOST_AFTER; fi
  key="$*"
  key=${key//[^A-Za-z0-9]/_}
  if [ ! -f "$dir/$key.json" ]; then
    echo "stand-in: no answer for: $*" >&2
    exit 2
  fi
  printf '%s\n' "$(<"$dir/$key.json")"
}
STUB

cat >"$stubs/pvesh" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
case "$1 $2" in
  "get /access/users")
    if [[ "$(<"$STUB_LOG/calls")" == *"pveum user token "[ar]* ]]; then answer "$@" | "$STUB_PY" "${0%/*}/_users.py" "$STUB_LOG"; else answer "$@"; fi ;;
  "get "*) answer "$@" ;;
  *) exit 0 ;;
esac
STUB
cat >"$stubs/_users.py" <<'PYEOF'
"""The host's users, with the tokens the recorded calls made and removed since: a token has the end date it was made with."""
import json, pathlib, re, sys
log = pathlib.Path(sys.argv[1])
users = json.load(sys.stdin)
for call in (log / "calls").read_text(encoding="utf-8").splitlines():
    made = re.fullmatch(r"pveum user token (add|remove) (\S+) (\S+)(?: --privsep 1 --expire (\d+) --comment (.*) --output-format json)?", call)
    for user in users if made and not (log / "mint-refused").exists() else ():
        if user["userid"] == made[2]:
            user["tokens"] = [t for t in user.get("tokens") or [] if t["tokenid"] != made[3]]
            if made[1] == "add":
                user["tokens"].append({"tokenid": made[3], "privsep": 1, "expire": int(made[4]), "comment": made[5]})
json.dump(users, sys.stdout)
PYEOF

cat >"$stubs/pveum" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
case "$1 $2 ${3:-}" in
  "user token permissions") answer "$@" ;;
  "user token add")
    : >"$STUB_LOG/minted"
    if [ -e "$STUB_LOG/mint-waits" ]; then sleep 1; fi
    if [ -e "$STUB_LOG/cut-off" ]; then # the power goes, right after the token was made
      rm "$STUB_LOG/cut-off"
      kill -9 "$(ps -o ppid= -p "$PPID" | tr -d ' ')" "$PPID"
      exit 1
    fi
    if [ -e "$STUB_LOG/mint-fails" ] || [ -e "$STUB_LOG/mint-refused" ]; then # made, and it failed then; or not made
      echo "stand-in pveum: create token failed" >&2
      exit 1
    fi
    printf '{"full-tokenid":"%s!%s","info":{"privsep":"1"},"value":"%s"}\n' "$4" "$5" "0a1b2c3d-1111-2222-3333-444455556666"
    ;;
  "acl modify "*) if [ -e "$STUB_LOG/grant-fails" ]; then case "$*" in *" --tokens "*) exit 1 ;; esac; fi ;;
  *) exit 0 ;;
esac
STUB

for name in lvs pvs lsblk ip; do   # reads: canned JSON
  cat >"$stubs/$name" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
case "$*" in
  "-json address show") echo '[{"ifname":"vmbr0"}]' ;;
  "-json route show table all") echo '[{"dst":"default"}]' ;;
  *) answer "$@" ;;
esac
STUB
done

for name in nft iptables-save ip6tables-save sysctl; do   # reads: what the packet filter held before
  cat >"$stubs/$name" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
echo "stand-in rule set of $(basename "$0")"
STUB
done

cat >"$stubs/hostname" <<'STUB'
#!/usr/bin/env bash
echo "${STUB_HOSTNAME:-ai-node3}"
STUB

cat >"$stubs/systemctl" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
if [ ! -t 0 ] && IFS= read -r line && [ -n "$line" ]; then basename "$0" >>"$STUB_LOG/was-given-a-line"; fi
wants="$RELAY_AGENT_BOOTSTRAP_TEST_ROOT/etc/systemd/system/multi-user.target.wants"
case "$*" in
  "disable --now relay-agent-host-pull.timer")
    if [ -e "$STUB_LOG/timer-stays" ]; then exit 1; fi
    if [ -e "$STUB_LOG/pull-begins-late" ]; then mv "$STUB_LOG/pull-begins-late" "$STUB_LOG/pull-runs"; fi ;;
  "show --property=ActiveState --value relay-agent-host-pull.service")
    if [ -e "$STUB_LOG/systemd-is-silent" ]; then exit 1; fi
    if [ -e "$STUB_LOG/pull-hangs" ]; then echo activating; exit 0; fi
    if [ -e "$STUB_LOG/pull-runs" ]; then mv "$STUB_LOG/pull-runs" "$STUB_LOG/pull-ends"; echo activating; exit 0; fi
    if [ -e "$STUB_LOG/pull-ends" ]; then # the last thing a run does
      rm "$STUB_LOG/pull-ends"
      echo written >"$RELAY_AGENT_BOOTSTRAP_TEST_ROOT/var/lib/prometheus/node-exporter/relay_agent_host_pull.prom"
    fi
    echo inactive ;;
  "enable relay-agent-store.service") mkdir -p "$wants" && ln -sf ../relay-agent-store.service "$wants/relay-agent-store.service" ;;
  "disable --now relay-agent-store.service") rm -f "$wants/relay-agent-store.service" ;;
  "reload-or-restart relay-agent-store.service") if [ -e "$STUB_LOG/maps" ]; then : >"$STUB_LOG/minted"; fi ;;
esac
[ ! -e "$STUB_LOG/systemctl-fails" ]
STUB

cat >"$stubs/blkid" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
if [ ! -t 0 ] && IFS= read -r line && [ -n "$line" ]; then basename "$0" >>"$STUB_LOG/was-given-a-line"; fi
if [ -e "$STUB_LOG/holds-something" ]; then echo "$2: TYPE=\"ext4\""; exit 0; fi
exit 2 # nothing found on the device
STUB

for name in pvesm apt-get ansible-playbook lvcreate vgcreate lvremove mkfs.ext4; do
  cat >"$stubs/$name" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
if [ ! -t 0 ] && IFS= read -r line && [ -n "$line" ]; then basename "$0" >>"$STUB_LOG/was-given-a-line"; fi
[ ! -e "$STUB_LOG/$(basename "$0")-fails" ]
STUB
done

# apt that is asked what it would do: $STUB_LOG/apt-says, or that every package it is asked for is new. In the form of apt 3.0 (Debian 13).
cat >>"$stubs/apt-get" <<'STUB'
[ $? -eq 0 ] || exit 1
[ "$1" = --simulate ] || exit 0
if [ -e "$STUB_LOG/apt-says" ]; then cat "$STUB_LOG/apt-says"; [ ! -e "$STUB_LOG/apt-ends-with-100" ] || exit 100; exit 0; fi
while [ "$1" != --no-install-recommends ]; do shift; done
shift
printf 'Reading package lists...\n0 upgraded, %s newly installed, 0 to remove and 7 not upgraded.\n' "$#"
for name in "$@"; do printf 'Inst %s (1:2.3-4+deb13u1 stand-in:13/stable [amd64])\n' "$name"; done
for name in "$@"; do printf 'Conf %s (1:2.3-4+deb13u1 stand-in:13/stable [amd64])\n' "$name"; done
STUB

# The packages of the host: $STUB_INSTALLED. As on a Proxmox host, openssl is there, unless a test says otherwise.
cat >"$stubs/dpkg-query" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
if [ -e "$STUB_LOG/dpkg-says" ]; then cat "$STUB_LOG/dpkg-says"; exit 0; fi
case " ${STUB_INSTALLED-openssl} " in
  *" ${!#} "*) echo installed ;;
  *) echo "dpkg-query: no packages found matching ${!#}" >&2; exit 1 ;;
esac
STUB

cat >"$stubs/pvecm" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
if [ -e "$STUB_LOG/pvecm-fails" ]; then echo "stand-in pvecm: cannot initialize the quorum service" >&2; exit 1; fi
if [ -e "$STUB_LOG/pvecm-says-nothing" ]; then exit 0; fi
# `pvecm status` ends in corosync-quorumtool -s, and that ends with 2 when it could read the status and there is no quorum.
if [ -e "$STUB_LOG/pvecm-no-quorum" ]; then printf 'Quorum information\nQuorate:          No\n'; exit 2; fi
printf 'Quorum information\nQuorate:          Yes\n'
STUB

# The edge. It answers each request as the checks of scripts/edge/smoke.py want it ($STUB_EDGE, below), and it keeps a list of its own.
cat >"$stubs/curl" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$STUB_LOG/curl"
{
  echo "== curl $*"
  env
} >>"$STUB_LOG/env"
if [ -e "$STUB_LOG/edge-is-silent" ]; then echo "curl: (7) stand-in: nobody answers" >&2; exit 7; fi
for _ in $(seq 600); do [ -e "$STUB_LOG/hold-edge" ] || break; sleep 0.1; done
while IFS='|' read -r tls path status location name; do
  if [ "${!#}" = "https://$tls$path" ] && [[ " $* " == *" -H Host: $name "* ]]; then
    if [ -e "$STUB_LOG/edge-lets-everybody-in" ]; then status=200; fi
    printf '%s https://%s' "$status" "$location"
    exit 0
  fi
done <"$STUB_EDGE"
echo "stand-in curl: no check asks for ${!#}" >&2
exit 97
STUB

# Tripwires: the script has no business calling these. A call is recorded and fails.
for name in qm pct; do
  cat >"$stubs/$name" <<'STUB'
#!/usr/bin/env bash
. "$(dirname "$0")/_record"
echo "stand-in $(basename "$0"): must never be called" >&2
exit 97
STUB
done
chmod +x "$stubs"/*

export PATH="$stubs:$PATH" STUB_PY="$PY"
for name in pveum pvesm pvesh pvecm curl apt-get dpkg-query systemctl ansible-playbook qm pct lvs pvs lsblk ip nft iptables-save \
  ip6tables-save sysctl hostname lvcreate vgcreate lvremove blkid mkfs.ext4; do
  found="$(command -v "$name" || true)"
  [ "$found" = "$stubs/$name" ] || abort "$name resolves to '$found', not to the stand-in $stubs/$name: refusing to run, a real command could be called"
done

# ---- the sample host and the fake OpenBao --------------------------------------------------------------------------
sample="$work/sample"
"$PY" "$here/test_relay_agent_owner_bootstrap.py" --write-sample "$sample" || abort "the sample could not be written"
[ -f "$sample/identity.yaml" ] && [ -d "$sample/host-fresh" ] && [ -d "$sample/host-applied" ] || abort "the sample is incomplete"
# What the edge has to answer a Proxmox host, read from the real checks: name, path, the first status that is right, the Location.
export STUB_EDGE="$work/edge"
"$PY" -B "$repo/scripts/edge/smoke.py" --as agent --emit-sh >"$work/edge.sh" || abort "scripts/edge/smoke.py gave no checks"
"$PY" - "$work/edge.sh" >"$STUB_EDGE" <<'PYEOF' || abort "the checks of the edge could not be read"
import shlex, sys
rows = [shlex.split(line)[1:] for line in open(sys.argv[1], encoding="utf-8") if line.startswith("chk ")]
assert rows and all(4 <= len(row) <= 6 for row in rows)
rows = [row + [""] * (6 - len(row)) for row in rows]
print(*("|".join((tls or name, path, status.split()[0], location, name)) for name, path, status, location, _, tls in rows), sep="\n")
PYEOF

pki="$work/pki"
mkdir -p "$pki"
: >"$pki/index.txt"
cat >"$pki/ca.cnf" <<CNF
[ca]
default_ca = d
[d]
new_certs_dir = $pki
database = $pki/index.txt
rand_serial = yes
default_md = sha256
policy = p
x509_extensions = v3
[p]
commonName = supplied
[req]
distinguished_name = dn
prompt = no
x509_extensions = v3
[dn]
CN = relay-agent-bootstrap-test-ca
[v3]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
CNF
cat >"$pki/server.cnf" <<'CNF'
[req]
distinguished_name = dn
prompt = no
[dn]
CN = localhost
CNF
api_address="$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["api_address"])' "$sample/plan.json" | tr -d '\r')"
# One server stands for both: OpenBao, and the node's API, of which the script looks at the certificate only.
cat >"$pki/server.ext" <<CNF
subjectAltName = IP:127.0.0.1,IP:$api_address,DNS:localhost,DNS:openbao.bootstrap-test.invalid
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
CNF
# Both began long ago: a client refuses one that begins now when the computer's clock is set back by a moment.
{
  openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -config "$pki/ca.cnf" \
    -keyout "$pki/ca.key" -out "$pki/ca.csr" &&
    openssl ca -batch -notext -config "$pki/ca.cnf" -selfsign -keyfile "$pki/ca.key" -startdate 20200101000000Z -days 2 \
      -in "$pki/ca.csr" -out "$pki/ca.crt" &&
    openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -config "$pki/server.cnf" \
      -keyout "$pki/server.key" -out "$pki/server.csr" &&
    openssl ca -batch -notext -config "$pki/ca.cnf" -cert "$pki/ca.crt" -keyfile "$pki/ca.key" -startdate 20200101000000Z -days 2 \
      -extfile "$pki/server.ext" -in "$pki/server.csr" -out "$pki/server.crt"
} >"$pki/openssl.log" 2>&1 || abort "openssl could not make the throwaway certificates: $(cat "$pki/openssl.log")"

cat >"$work/fakebao.py" <<'PYEOF'
"""A stand-in OpenBao on 127.0.0.1: records every request, answers what the bootstrap needs."""
import http.server, json, pathlib, ssl, sys, time

cert, key, log = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])
PROVISIONED = json.load(open(sys.argv[4], encoding="utf-8"))
SIGNER = "auth/kubernetes/role/relay-agent-host-signer"

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _serve(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        with open(log / "requests.jsonl", "a", encoding="utf-8") as out:
            out.write(json.dumps({"method": self.command, "path": self.path, "body": body,
                                  "token_header": self.headers.get("X-Vault-Token", ""),
                                  "other_headers": {k: v for k, v in self.headers.items() if k != "X-Vault-Token"}}) + "\n")
        status, answer = 404, {"errors": ["no such path"]}
        if self.path in ("/v1/auth/token/lookup-self", "/v1/sys/capabilities-self") and (log / "deny-self").exists():
            status, answer = 403, {"errors": ["permission denied"]}
        elif self.path == "/v1/auth/kubernetes/login":
            asked, known = json.loads(body), json.loads((log / "logins.json").read_text(encoding="utf-8"))
            if (log / "closed").exists() or asked["role"] not in known["roles"]:
                status, answer = 400, {"errors": ["invalid role name \"%s\"" % asked["role"]]}
            elif asked["jwt"] != known["jwt"]:
                status, answer = 403, {"errors": ["permission denied"]}
            else:
                extra = ["default"] if (log / "wide").exists() else []
                status, answer = 200, {"auth": {"client_token": known["roles"][asked["role"]], "policies": [asked["role"], *extra],
                                                "token_policies": [asked["role"], *extra], "lease_duration": 600,
                                                "num_uses": 1 if asked["role"] == "relay-agent-release-key-read" else 0}}
        elif self.path == "/v1/auth/token/lookup-self":
            status, answer = 200, {"data": {"ttl": 500, "policies": ["relay-agent-iac-bootstrap"]}}
        elif self.path == "/v1/sys/capabilities-self":
            status, answer = 200, {"data": {p: ["create", "update"] for p in json.loads(body)["paths"]}}
        elif self.path == "/v1/auth/token/revoke-self":
            status, answer = 204, None
        elif self.path == "/v1/sys/health":
            status, answer = 200, {"initialized": True, "sealed": False}
        elif (self.path == "/v1/transit/keys/relay-agent-host-release" and (log / "transit-key.json").exists() and
              self.headers.get("X-Vault-Token") == json.loads((log / "logins.json").read_text(encoding="utf-8"))["roles"]["relay-agent-release-key-read"]):
            status, answer = 200, {"data": json.loads((log / "transit-key.json").read_text(encoding="utf-8"))}
        elif self.path.startswith("/v1/transit/"):
            status, answer = 403, {"errors": ["permission denied"]}
        elif self.path == "/v1/" + SIGNER and (log / "no-signer").exists():
            pass
        elif self.path[4:] in PROVISIONED:
            status, answer = 200, {"data": PROVISIONED[self.path[4:]]}
        elif "/data/" in self.path:
            refuse = log / ("fail-facts" if self.path.endswith("/host-facts") else "fail-kv")
            for _ in range(600):  # the run is held here until the test has done something to it
                if self.path.endswith("/host-facts") or not (log / "hold-kv").exists():
                    break
                time.sleep(0.1)
            refused = refuse.exists() and self.path.endswith(refuse.read_text().strip())  # a path in the file: only that one
            status, answer = (500, {"errors": ["stand-in: write refused"]}) if refused else (200, {"data": {"version": 1}})
        raw = b"" if answer is None else json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PUT = _serve

server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(cert, key)
server.socket = context.wrap_socket(server.socket, server_side=True)
(log / "port").write_text(str(server.server_address[1]))
server.serve_forever()
PYEOF
baolog="$work/bao"
mkdir -p "$baolog"
[ -f "$sample/provisioned.json" ] || abort "the sample has no OpenBao side"
printf '{"jwt": "%s", "roles": {"relay-agent-iac-bootstrap": "%s", "relay-agent-release-key-read": "%s"}}' \
  "$CLUSTER_CANARY" "$BAO_CANARY" "$KEY_CANARY" >"$baolog/logins.json"
"$PY" "$work/fakebao.py" "$pki/server.crt" "$pki/server.key" "$baolog" "$sample/provisioned.json" &
server_pid=$!
for _ in $(seq 1 100); do
  [ -s "$baolog/port" ] && break
  sleep 0.1
done
[ -s "$baolog/port" ] || abort "the fake OpenBao did not start"
bao_addr="https://127.0.0.1:$(cat "$baolog/port")"

# ---- harness ---------------------------------------------------------------------------------------------------------
fails=0
checks=0
pass() { checks=$((checks + 1)); printf 'ok   %s\n' "$1"; }
fail() {
  checks=$((checks + 1))
  fails=$((fails + 1))
  printf 'FAIL %s\n' "$1"
}
check() { # check NAME COMMAND...
  local name="$1"
  shift
  if "$@"; then pass "$name"; else fail "$name"; fi
}

# new_run NAME HOST [HOST_AFTER]: a fresh log, a fresh fake-OpenBao record, the host answers to use.
new_run() {
  run="$work/run.$1"
  mkdir -p "$run"
  rm -rf "${root:?}"/var/lib/relay-agent-bootstrap/pending.* # what a run that failed left on its host
  export STUB_LOG="$run" STUB_HOST="$sample/$2" STUB_HOST_AFTER="${3:+$sample/$3}"
  : >"$run/calls"
  : >"$run/env"
  : >"$baolog/requests.jsonl"
  rm -f "$baolog/fail-kv" "$baolog/fail-facts" "$baolog/deny-self" "$baolog/no-signer" "$baolog/closed" "$baolog/wide" "$baolog/hold-kv"
  out="$run/out"
  rc=0
}
root="$work/root"
mkdir -p "$root/etc/pve"
cp "$pki/ca.crt" "$root/etc/pve/pve-root-ca.pem"
printf '127.0.0.1:%s' "$(cat "$baolog/port")" >"$root/pve-api-connect"
# The merge rule of main: a stand-in that says yes, takes the forge token as the real one does and records that it came.
# Without this file the script uses the real one (section 4b).
cat >"$work/merge-rule.py" <<PYEOF
import pathlib, sys
if sys.argv[1:] in (["read"], ["compare"]):
    pathlib.Path("$work/forge-asked").write_text(sys.argv[1])
    line = sys.stdin.readline().strip()
    pathlib.Path("$work/forge-token-came").write_text("yes" if line == pathlib.Path("$work/forge-token").read_text() else "no")
    print("main: held (stand-in)")
    sys.exit(3 if pathlib.Path("$work/main-is-open").exists() else 0)
PYEOF
printf '%s' "$FORGE_CANARY" >"$work/forge-token"
cp "$work/merge-rule.py" "$root/merge-rule.py"
# boot [token on stdin|-] ARGS...: run the script against the sample identity and the scratch root.
boot() {
  local token=$1
  shift
  if [ "$token" = - ]; then
    env TMPDIR="$work/tmp" RELAY_AGENT_BOOTSTRAP_TEST_ROOT="$root" bash "$script" \
      --identity "$sample/identity.yaml" --vnets "$sample/vnets.yaml" --site "$sample/site.yaml" "$@" >"$out" 2>&1 </dev/null
  else
    case " $* " in *" identity "* | *" rotate "*) token="$FORGE_CANARY"$'\n'"$token" ;; esac # asked for first
    printf '%s\n' "$token" | env TMPDIR="$work/tmp" RELAY_AGENT_BOOTSTRAP_TEST_ROOT="$root" bash "$script" \
      --identity "$sample/identity.yaml" --vnets "$sample/vnets.yaml" --site "$sample/site.yaml" "$@" >"$out" 2>&1
  fi
  rc=$?
}
with_bao() {
  unset RELAY_AGENT_OPENBAO_CONNECT
  export RELAY_AGENT_OPENBAO_ADDR="$bao_addr" RELAY_AGENT_OPENBAO_CA="$pki/ca.crt"
}
without_bao() { unset RELAY_AGENT_OPENBAO_ADDR RELAY_AGENT_OPENBAO_CA RELAY_AGENT_OPENBAO_CONNECT; }

# What changes a host: every call that is not a read.
mutating() { grep -v -E '^(dpkg-query -W |apt-get --simulate -o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache= -o Dir::Log::Planner= -o Dir::Log::Solver= |pvesh get |pvecm status$|pveum user token permissions |lvs |pvs |lsblk |ip -json |nft --stateless list ruleset$|iptables-save$|ip6tables-save$|sysctl net\.[a-z0-9. _]*$|systemctl show --property=ActiveState )' "$run/calls" || true; }
no_calls() { [ ! -s "$run/calls" ]; }
no_mutation() { [ -z "$(mutating)" ]; }
bao_requests() { wc -l <"$baolog/requests.jsonl" | tr -d ' '; }
rc_is() { [ "$rc" -eq "$1" ]; }
out_has() { grep -q -F -- "$1" "$out"; }
out_lacks() { ! grep -q -F -- "$1" "$out"; }
# The canaries are in no recorded argv, no recorded environment and nothing the script printed.
no_canary_outside_openbao() {
  local file
  for file in "$run/calls" "$run/env" "$out"; do
    if grep -q -F -e "$PVE_CANARY" -e "$BAO_CANARY" -e "$KEY_CANARY" -e "$CLUSTER_CANARY" -e "$FORGE_CANARY" "$file"; then
      echo "     a canary is in $file" >&2
      return 1
    fi
  done
  # nor in anything the run left on disk: the scratch root, and the temp directory the script used
  # (into a variable, not a pipe to `grep -q`: under pipefail its early exit could hide a match)
  local found
  found="$(grep -r -l -F -e "$PVE_CANARY" -e "$BAO_CANARY" -e "$KEY_CANARY" -e "$CLUSTER_CANARY" -e "$FORGE_CANARY" "$root" "$work/tmp" 2>/dev/null || true)"
  if [ -n "$found" ]; then
    echo "     a canary is in a file under $root or $work/tmp" >&2
    return 1
  fi
}
tmp_is_clean() { [ -z "$(ls -A "$work/tmp")" ]; }
never_tripped() { ! grep -q -E '^(qm|pct)( |$)' "$work"/run.*/calls; }
# Only `host` asks the edge, with anonymous GETs: a name, the address of the edge, and nothing that sends something or logs in.
edge_only_from_host() { [ -z "$(find "$work" -path '*/run.*/curl' ! -path '*/run.host*/curl')" ]; }
edge_was_only_read() {
  ! grep -v -q -E ' --resolve [a-z0-9.-]+:443:[0-9.]+ .* https://[a-z0-9.-]+/[^ ]*$' "$run/curl" \
    && ! grep -q -E ' (-X|--request|-d|--data[a-z-]*|-F|--form|-T|--upload-file|-u|--user|-b|--cookie|-K|--config|-k|--insecure|-E|--cert) ' "$run/curl"
}

check "bash -n" bash -n "$script"

# ---- 1. everything unset refuses before any call ---------------------------------------------------------------------
new_run committed host-fresh
with_bao
env TMPDIR="$work/tmp" RELAY_AGENT_BOOTSTRAP_TEST_ROOT="$root" bash "$script" identity >"$out" 2>&1 </dev/null
rc=$?
# The committed identity file is complete. The sample host does not match it (its thin pool has another name), so
# the preflight stops before the token prompt and before any change.
check "the committed identity file: makes a plan, and is stopped by what the host holds" [ "$rc" -ne 0 -a -z "$(mutating)" ]
check "the committed identity file: OpenBao got no token" [ "$(grep -c 'kubernetes/login\|lookup-self' "$baolog/requests.jsonl")" = 0 ]

"$PY" - "$sample/identity.yaml" "$work/null.yaml" <<'PYEOF'
import sys
text = open(sys.argv[1], encoding="utf-8").read()
open(sys.argv[2], "w", encoding="utf-8").write(text.replace("vm_disk: sample-thin", "vm_disk: null"))
PYEOF
new_run null host-fresh
with_bao
boot "$CLUSTER_CANARY" --identity "$work/null.yaml" identity
check "an identity file with a null: refused" rc_is 2
check "an identity file with a null: nothing was called" no_calls
check "an identity file with a null: OpenBao was not contacted" [ "$(bao_requests)" = 0 ]
check "an identity file with a null: says why" out_has "the identity file is not complete"

new_run noaddr host-fresh
without_bao
boot "$CLUSTER_CANARY" identity
check "no OpenBao address: refused" rc_is 2
check "no OpenBao address: nothing was called" no_calls
check "no OpenBao address: names the variable" out_has "RELAY_AGENT_OPENBAO_ADDR is not set"

# The committed address and CA (here: the test's own copies under the scratch root) serve when nothing is set.
printf 'openbao_agent_addr: "https://openbao.bootstrap-test.invalid:%s"\nopenbao_agent_hosts_entries:\n  - "127.0.0.9 openbao.bootstrap-test.invalid"\n  - "127.0.0.1 openbao.bootstrap-test.invalid"\n' \
  "$(cat "$baolog/port")" >"$root/openbao-defaults.yml"
cp "$pki/ca.crt" "$root/openbao-ca.crt"
new_run committed-addr host-fresh
without_bao
boot - preflight
check "no OpenBao setting: the committed address, CA and node addresses are used" [ "$rc" -eq 0 -a "$(grep -c '/v1/sys/health' "$baolog/requests.jsonl")" -ge 1 ]
check "no OpenBao setting: the preflight says OpenBao answers" out_has "openbao.bootstrap-test.invalid"
rm -rf "$root/openbao-defaults.yml" "$root/openbao-ca.crt" "${root:?}/var"

new_run noca host-fresh
export RELAY_AGENT_OPENBAO_ADDR="$bao_addr"
unset RELAY_AGENT_OPENBAO_CA
boot "$CLUSTER_CANARY" identity
check "no CA file: refused" rc_is 2
check "no CA file: nothing was called" no_calls
check "no CA file: OpenBao was not contacted" [ "$(bao_requests)" = 0 ]

new_run badca host-fresh
export RELAY_AGENT_OPENBAO_CA="$work/no-such-ca.crt"
boot "$CLUSTER_CANARY" identity
check "CA file that does not exist: refused, nothing called" [ "$rc" -eq 2 -a ! -s "$run/calls" ]

new_run http host-fresh
export RELAY_AGENT_OPENBAO_ADDR="http://127.0.0.1:1" RELAY_AGENT_OPENBAO_CA="$pki/ca.crt"
boot "$CLUSTER_CANARY" identity
check "http:// address: refused, nothing called" [ "$rc" -eq 2 -a ! -s "$run/calls" ]

new_run dryunset host-fresh
without_bao
boot - --dry-run identity
check "a dry run refuses the same unset address" [ "$rc" -eq 2 -a ! -s "$run/calls" ]

# ---- 2. --dry-run changes nothing ------------------------------------------------------------------------------------
new_run dry host-fresh
with_bao
root_before="$(find "$root" | sort)"
boot - --dry-run identity
check "dry run: exit 0" rc_is 0
check "dry run: no mutating stand-in was called" no_mutation
check "dry run: the host was read" grep -q '^pvesh get /access/acl' "$run/calls"
check "dry run: prints the pveum plan" out_has "DRY-RUN: pveum pool add relay-agent-vms"
check "dry run: prints the token step without a secret" out_has "DRY-RUN: pveum user token add relay-iac-vm@pve iac --privsep 1"
check "dry run: prints the next-id change" out_has "DRY-RUN: pvesh set /cluster/options --next-id lower=100\\,upper=3999"
check "dry run: OpenBao was not contacted and no token asked for" [ "$(bao_requests)" = 0 ]
check "dry run: wrote nothing under the scratch root" [ "$(find "$root" | sort)" = "$root_before" ]
check "dry run: prints the store: its cap, its files, its storages" out_has "DRY-RUN: lvcreate --yes --type thin --virtualsize 200G --thinpool samplepool"
check "dry run: names the files it would install" out_has "DRY-RUN: install /etc/systemd/system/relay-agent-store.service (mode 0644)"

new_run wrong-node host-fresh
with_bao
export STUB_HOSTNAME=ai-node1
boot "$CLUSTER_CANARY" identity
check "identity on another host than the plan's node: refused, nothing read or changed" [ "$rc" -eq 2 -a ! -s "$run/calls" ]
check "identity on another host: names the right one" out_has "on ai-node3, the node identity.yaml names (this is ai-node1)"
unset STUB_HOSTNAME

# ---- 3. identity on a host that was never bootstrapped ---------------------------------------------------------------
new_run identity host-fresh host-applied
with_bao
before=$(date +%s)
boot "$CLUSTER_CANARY" identity
check "identity: exit 0 (and the read-back verifies)" rc_is 0
check "identity: the read-back ran and was clean" out_has "verify: ok (4 tokens"

# The expected commands, derived here from the planner's JSON alone (not from the library under test):
# pools, roles, users, next-id, every user's rows, then per token the mint and its rows.
"$PY" - "$sample/plan.json" >"$run/expected" <<'PYEOF'
import json, sys
plan = json.load(open(sys.argv[1], encoding="utf-8"))
tokens = {t["name"]: t for t in plan["tokens"]}
for pool in plan["pools"]:
    print(f"pveum pool add {pool['id']} --comment {pool['comment']}")
for role in plan["roles"]:
    print(f"pveum role add {role['id']} --privs {','.join(role['privileges'])}")
for user in plan["users"]:
    print(f"pveum user add {user['id']} --comment {user['comment']}")
store, node = plan["store"], plan["node"]
print(f"lvcreate --yes --type thin --virtualsize {store['size_gib']}G --thinpool {store['source_pool']} --name relay-agent-store {store['source_vg']}")
print("systemctl daemon-reload\nsystemctl enable relay-agent-store.service\nsystemctl reload-or-restart relay-agent-store.service")
print(f"vgcreate {store['vg']} /dev/mapper/relayagentstore")
print(f"lvcreate --yes --type thin-pool --size {store['pool_gib']}G --poolmetadatasize 1G --zero y --name {store['pool']} {store['vg']}")
print(f"lvcreate --yes --type linear --size {store['image_gib']}G --name image {store['vg']}")
print(f"blkid -p /dev/{store['vg']}/image\nmkfs.ext4 -q -L relay-agent-img /dev/{store['vg']}/image")
print("systemctl reload-or-restart relay-agent-store.service")
print(f"pvesm add lvmthin {store['vm_disk_id']} --vgname {store['vg']} --thinpool {store['pool']} --content images --nodes {node}")
print(f"pvesm add dir {store['image_id']} --path /var/lib/relay-agent-image --content import,snippets --is_mountpoint yes --nodes {node}")
print(f"pvesh set /cluster/options --next-id lower={plan['next_id']['lower']},upper={plan['next_id']['upper']}")
for token in plan["tokens"]:
    for row in plan["acls"]:
        if row["token"] == token["name"]:
            print(f"pveum acl modify {row['path']} --users {token['user']} --roles {row['role']} --propagate {int(row['propagate'])}")
for token in plan["tokens"]:
    print(f"pveum user token add {token['user']} {token['token_id']} --privsep 1 --expire EXPIRE --comment {token['comment']} --output-format json")
    for row in plan["acls"]:
        if row["token"] == token["name"]:
            print(f"pveum acl modify {row['path']} --tokens {token['user']}!{token['token_id']} --roles {row['role']} --propagate {int(row['propagate'])}")
PYEOF
tr -d '\r' <"$run/expected" >"$run/expected.lf"
mutating | sed -E 's/--expire [0-9]+/--expire EXPIRE/' >"$run/actual"
if diff -u "$run/expected.lf" "$run/actual" >"$run/diff"; then
  pass "identity: the exact ordered command list ($(wc -l <"$run/actual" | tr -d ' ') commands)"
else
  fail "identity: the exact ordered command list"
  sed 's/^/     /' "$run/diff" | head -40
fi
expire=$(grep -m1 -o -E -- '--expire [0-9]+' "$run/calls" | cut -d' ' -f2)
check "identity: tokens expire 90 days from now" [ "${expire:-0}" -ge $((before + 90 * 86400)) -a "${expire:-0}" -le $((before + 90 * 86400 + 600)) ]
check "identity: every ACL row carries an explicit --propagate" [ "$(grep -c '^pveum acl modify' "$run/calls")" = "$(grep -c -E '^pveum acl modify .* --propagate [01]$' "$run/calls")" ]
check "identity: the canaries reached no argv, no environment, no output, no file" no_canary_outside_openbao
check "identity: the script's temp directory is gone" tmp_is_clean

# The secret is in the fake OpenBao's request BODIES, four times, and nowhere else in its record; the OpenBao
# token is in the request HEADER only.
"$PY" - "$baolog/requests.jsonl" "$PVE_CANARY" "$BAO_CANARY" "$sample/plan.json" "$pki/ca.crt" "$CLUSTER_CANARY" >"$run/bao-report" 2>&1 <<'PYEOF'
import json, sys
rows = [json.loads(line) for line in open(sys.argv[1], encoding="utf-8")]
secret, token, plan = sys.argv[2], sys.argv[3], json.load(open(sys.argv[4], encoding="utf-8"))
problems = []
writes = [r for r in rows if "/data/" in r["path"]]
want = {f"/v1/{t['openbao']['mount']}/data/{t['openbao']['path']}":
        {"data": {t["openbao"]["field"]: f"{t['user']}!{t['token_id']}={secret}"}} for t in plan["tokens"]}
got = {r["path"]: json.loads(r["body"]) for r in writes}
facts = got.pop("/v1/af/data/relay-agent-iac/host-facts", {}).get("data", {})
if facts.pop("captured_at", "")[:2] != "20" or facts != {
        "proxmox_ca_certificate": open(sys.argv[5], encoding="ascii").read(),
        "corosync_link_networks": ["192.0.2.0/24"], "migration_networks": ["192.0.2.0/24"]}:
    problems.append(f"the host facts are not the sample host's: {facts}")
if got != want or len(writes) != len(want) + 1:
    problems.append(f"the KV writes are not exactly the plan's: {sorted(got)}")
first = rows.pop(0)
if (first["path"], json.loads(first["body"] or "null"), first["token_header"]) != (
        "/v1/auth/kubernetes/login", {"role": "relay-agent-iac-bootstrap", "jwt": sys.argv[6]}, ""):
    problems.append("the first request is not the login with the cluster's token, in its body")
if any(sys.argv[6] in json.dumps(r) for r in rows):
    problems.append("the cluster's token was sent a second time")
for r in rows:
    if r["token_header"] != token:
        problems.append(f"{r['path']}: the request did not carry the token in X-Vault-Token")
    if token in r["path"] or token in r["body"] or token in json.dumps(r["other_headers"]):
        problems.append(f"{r['path']}: the OpenBao token is outside the X-Vault-Token header")
    if secret in r["path"] or secret in json.dumps(r["other_headers"]) or (secret in r["body"] and "/data/" not in r["path"]):
        problems.append(f"{r['path']}: the Proxmox secret is outside a KV body")
paths = [r["path"] for r in rows]
if paths[:2] != ["/v1/auth/token/lookup-self", "/v1/sys/capabilities-self"]:
    problems.append(f"the token was not checked first: {paths[:2]}")
if paths[-1] != "/v1/auth/token/revoke-self":
    problems.append(f"the token was not revoked at the end: {paths[-1]}")
print("\n".join(problems))
sys.exit(1 if problems else 0)
PYEOF
if [ $? -eq 0 ]; then pass "identity: one login with the cluster's token; OpenBao got exactly the four credentials and the public facts, in bodies; the token in the header only; checked first, revoked last"; else
  fail "identity: what OpenBao received"
  sed 's/^/     /' "$run/bao-report"
fi
check "identity: the token check came before the first change" [ "$(grep -n -m1 'openbao: the token can write' "$out" | cut -d: -f1)" -lt "$(grep -n -m1 '^+ ' "$out" | cut -d: -f1)" ]
check "identity: the store's script is installed, byte for byte, and can run" [ -x "$root/usr/local/sbin/relay-agent-store" ]
check "identity: the store's script is this checkout's" cmp -s "$repo/scripts/relay-agent-store.sh" "$root/usr/local/sbin/relay-agent-store"
check "identity: the store's unit names the sample's volume group" grep -q '^Environment=RELAY_AGENT_STORE_VG=samplestore$' "$root/etc/systemd/system/relay-agent-store.service"
before_dir="$root/var/lib/relay-agent-bootstrap/before"
check "identity: the packet filter as it was before is recorded" [ -f "$before_dir/complete" -a "$(cat "$before_dir/nft-ruleset.txt")" = "stand-in rule set of nft" -a "$(cat "$before_dir/iptables-save.txt")" = "stand-in rule set of iptables-save" -a -s "$before_dir/forwarding.txt" -a -s "$before_dir/route.json" ]
check "identity: it is recorded before the first change on the host" [ "$(grep -n -m1 '^nft ' "$run/calls" | cut -d: -f1)" -lt "$(grep -n -m1 '^pveum pool add' "$run/calls" | cut -d: -f1)" ]
check "identity: the earlier next-id range is recorded for teardown" grep -q '"lower": 100' "$root/var/lib/relay-agent-bootstrap/next-id.saved.json"

# ---- 4. a delivery that fails removes the token just minted ----------------------------------------------------------
new_run delivery-fails host-fresh host-applied
with_bao
: >"$baolog/fail-kv"
boot "$CLUSTER_CANARY" identity
rm -f "$baolog/fail-kv"
check "failed delivery: exit 3" rc_is 3
check "failed delivery: the token just minted is removed" [ "$(mutating | grep -c '^pveum user token remove')" = 1 ]
check "failed delivery: nothing after it ran" [ "$(mutating | tail -1)" = "pveum user token remove relay-iac-vm@pve iac" ]
check "failed delivery: only one token was minted" [ "$(grep -c '^pveum user token add' "$run/calls")" = 1 ]
check "failed delivery: says so" out_has "was not delivered to OpenBao"
check "failed delivery: the canaries reached no argv, no environment, no output, no file" no_canary_outside_openbao
check "failed delivery: the OpenBao token is still revoked" grep -q 'revoke-self' "$baolog/requests.jsonl"

# ---- 4a. a login that is not the bootstrap's, and a run that is cut off ------------------------------------------------
new_run login-closed host-fresh host-applied
with_bao
: >"$baolog/closed"
boot "$CLUSTER_CANARY" identity
check "identity while the two logins are closed: refused before the first change" [ "$rc" -eq 2 -a -z "$(mutating)" -a "$(bao_requests)" = 1 ]
check "identity while the two logins are closed: says what opens them" out_has "bootstrap_login.open_until"
new_run login-wide host-fresh host-applied
with_bao
: >"$baolog/wide"
boot "$CLUSTER_CANARY" identity
check "a login that holds a second policy: refused before the first change" [ "$rc" -eq 2 -a -z "$(mutating)" ]
check "a login that holds a second policy: nothing asked with it, and given back at once" [ "$(bao_requests)" = 2 -a "$(tail -1 "$baolog/requests.jsonl" | grep -c revoke-self)" = 1 ]
check "a login that holds a second policy: the canaries reached no argv, no environment, no output, no file" no_canary_outside_openbao
new_run login-typed-wrong host-fresh host-applied
with_bao
boot "$BAO_CANARY" identity
check "an OpenBao token where the cluster's is asked for: refused, sent nowhere" [ "$rc" -eq 2 -a -z "$(mutating)" -a "$(bao_requests)" = 0 ]
check "an OpenBao token where the cluster's is asked for: not shown" no_canary_outside_openbao

cat >"$work/cut-off.py" <<'PYEOF'
"""Runs `identity` in a process group of its own, waits until the delivery of a Proxmox token hangs, and signals the group. With
SIGNAL:alone the script alone gets it, as from the shell around it when the time is up: the delivery goes on then. With NO-MARK nobody is
told anything: a link that leads nowhere is where the script marks the delivered token, so the mark cannot be written."""
import os, pathlib, signal, subprocess, sys, time
name, out, log, tmp, root, script, sample = sys.argv[1:]
name, _, alone = name.partition(":")
with open(out, "wb") as sink:
    child = subprocess.Popen(["bash", script, "--identity", f"{sample}/identity.yaml", "--vnets", f"{sample}/vnets.yaml", "--site",
                              f"{sample}/site.yaml", "identity"], stdin=sys.stdin, stdout=sink, stderr=sink, start_new_session=True,
                             env={**os.environ, "TMPDIR": tmp, "RELAY_AGENT_BOOTSTRAP_TEST_ROOT": root},
                             preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
end = time.time() + 60
while time.time() < end and '"path": "/v1/af/data/relay-agent-iac/pve' not in pathlib.Path(log, "requests.jsonl").read_text(encoding="utf-8"):
    time.sleep(0.1)
if name == "NO-MARK":
    plan, = pathlib.Path(tmp).glob("*/plan.json")
    plan.with_name("delivered").symlink_to(pathlib.Path(tmp, "no-such-directory", "x"))
else:
    (os.kill if alone else os.killpg)(child.pid, getattr(signal, "SIG" + name))
time.sleep(0.5)
pathlib.Path(log, "hold-kv").unlink()
sys.exit(child.wait(timeout=120) % 256)
PYEOF
for signal in TERM INT HUP; do
  new_run "cut-off-$signal" host-fresh host-applied
  with_bao
  : >"$baolog/hold-kv"
  printf '%s\n%s\n' "$FORGE_CANARY" "$CLUSTER_CANARY" | "$PY" "$work/cut-off.py" "$signal" "$out" "$baolog" "$work/tmp" "$root" "$script" "$sample"
  rc=$?
  check "cut off by $signal in the middle of a delivery: not a success" [ "$rc" -ne 0 ]
  check "cut off by $signal: the login is given back, as the last request" [ "$(tail -1 "$baolog/requests.jsonl" | grep -c revoke-self)" = 1 ]
  made="$(mutating | sed -n 's/^pveum user token add \([^ ]* [^ ]*\) .*/\1/p' | tail -1)"
  check "cut off by $signal: the Proxmox token that was on its way is removed, as the last change" [ -n "$made" -a "$(mutating | tail -1)" = "pveum user token remove $made" ]
  check "cut off by $signal: no file is left" tmp_is_clean
  check "cut off by $signal: the canaries reached no argv, no environment, no output, no file" no_canary_outside_openbao
done

new_run facts-fail host-fresh host-applied
with_bao
: >"$baolog/fail-facts"
boot "$CLUSTER_CANARY" identity
check "facts that OpenBao does not take: refused before the first change on the host" [ "$rc" -eq 2 -a -z "$(mutating)" ]
check "facts that OpenBao does not take: says so, and the token is still revoked" [ "$(grep -c 'the host facts were not written' "$out")" = 1 -a "$(tail -1 "$baolog/requests.jsonl" | grep -c revoke-self)" = 1 ]

# The bootstrap policy lets a token look itself up, so a token that may not is a wrong one: refused before the
# first change on the host, not found out by the first delivery.
new_run no-self-check host-fresh host-applied
with_bao
: >"$baolog/deny-self"
boot "$CLUSTER_CANARY" identity
rm -f "$baolog/deny-self"
check "a token that may not look itself up: refused, exit 2" rc_is 2
check "a token that may not look itself up: says nothing was changed" out_has "Nothing was changed"
check "a token that may not look itself up: nothing was changed on the host" no_mutation
check "a token that may not look itself up: nothing was written to OpenBao" [ "$(grep -c '"path": "/v1/af/data/' "$baolog/requests.jsonl")" = 0 ]
check "a token that may not look itself up: the canaries reached no argv, no environment, no output, no file" no_canary_outside_openbao

printf 'the first record\n' >"$before_dir/nft-ruleset.txt"
new_run identity-no-signer host-fresh host-applied
with_bao
: >"$baolog/no-signer"
boot "$CLUSTER_CANARY" identity
check "a second run does not record the rule sets again" [ "$(cat "$before_dir/nft-ruleset.txt")" = "the first record" ]
check "identity while the release signer has no login in OpenBao: refused, nothing changed" [ "$rc" -eq 2 -a -z "$(mutating)" ]
check "identity while the release signer has no login: names it" out_has "auth/kubernetes/role/relay-agent-host-signer: HTTP 404"
# The two tokens are all that `identity` asks for: a third line on standard input is read by nobody, and no command after them has
# it on its own standard input. So it is with the tokens themselves, when no Proxmox token is to be made and they are not read.
new_run identity-one-prompt host-fresh host-applied
with_bao
printf '%s\n%s\n%s\n' "$FORGE_CANARY" "$CLUSTER_CANARY" "CANARYsecondLINE" | env TMPDIR="$work/tmp" RELAY_AGENT_BOOTSTRAP_TEST_ROOT="$root" bash "$script" \
  --identity "$sample/identity.yaml" --vnets "$sample/vnets.yaml" --site "$sample/site.yaml" identity >"$out" 2>&1
check "identity asks for the two tokens and nothing else" [ "$?" -eq 0 -a "$(grep -c 'CANARYsecondLINE' "$baolog/requests.jsonl" "$run/calls" "$run/env" "$out" | cut -d: -f2 | sort -u)" = 0 ]
check "identity: no command after the tokens has what is left of standard input" [ ! -e "$run/was-given-a-line" -a "$(grep -c '^lvcreate ' "$run/calls")" -gt 0 ]
# A name this machine's DNS does not know, reached at a given address; the certificate is checked for the name.
new_run connect-to host-fresh host-applied
with_bao
export RELAY_AGENT_OPENBAO_ADDR="https://openbao.bootstrap-test.invalid:$(cat "$baolog/port")" RELAY_AGENT_OPENBAO_CONNECT=127.0.0.1
boot "$CLUSTER_CANARY" identity
check "RELAY_AGENT_OPENBAO_CONNECT: a name DNS does not know is reached at the given address" [ "$rc" -eq 0 -a "$(grep -c '"path": "/v1/af/data/' "$baolog/requests.jsonl")" = 5 ]
new_run connect-wrong-name host-fresh host-applied
with_bao
export RELAY_AGENT_OPENBAO_ADDR="https://not-in-the-certificate.invalid:$(cat "$baolog/port")" RELAY_AGENT_OPENBAO_CONNECT=127.0.0.1
boot "$CLUSTER_CANARY" identity
check "RELAY_AGENT_OPENBAO_CONNECT: a name the certificate does not carry is still refused" [ "$rc" -ne 0 -a "$(bao_requests)" = 0 ]
check "RELAY_AGENT_OPENBAO_CONNECT: and no token was minted for it" [ "$(grep -c '^pveum user token add' "$run/calls")" = 0 ]

new_run mint-fails host-fresh host-applied
with_bao
: >"$run/mint-fails"
boot "$CLUSTER_CANARY" identity
check "failed mint: exit 3, and the half-made token is removed" [ "$rc" -eq 3 -a "$(mutating | tail -1)" = "pveum user token remove relay-iac-vm@pve iac" ]
check "failed mint: no credential was written to OpenBao, the public facts only" [ "$(grep '"path": "/v1/af/data/' "$baolog/requests.jsonl" | grep -c -v '/relay-agent-iac/host-facts"')" = 0 ]

# ---- 4b. no Proxmox token while main is not held ---------------------------------------------------------------------
new_run main-is-open host-fresh host-applied
with_bao
: >"$work/main-is-open"
boot "$CLUSTER_CANARY" identity
check "a merge rule that is not enough: refused before any change" [ "$rc" -eq 2 -a -z "$(mutating)" ]
check "a merge rule that is not enough: OpenBao got no token" [ "$(grep -c 'kubernetes/login\|lookup-self' "$baolog/requests.jsonl")" = 0 ]
check "the forge token arrives on standard input, and nowhere else" [ "$(cat "$work/forge-token-came")" = yes ]
check "the first tokens also need the files of the final cut" [ "$(cat "$work/forge-asked")" = compare ]
check "a merge rule that is not enough: the canaries reached no argv, no environment, no output, no file" no_canary_outside_openbao
rm "$work/main-is-open"
new_run no-forge-token host-fresh host-applied
with_bao
rm "$root/merge-rule.py"
boot - identity
check "the committed script: without a forge token nothing is asked and nothing is changed" [ "$rc" -eq 2 -a -z "$(mutating)" ]
check "the committed script: it says why" out_has "standard input held no forge token"
boot - --dry-run identity
check "the committed script: a dry run says that a real one reads the rule first" out_has "a real run first reads the merge rule of main"
new_run no-token-to-create host-applied
with_bao
rm -f "$root/merge-rule.py"
boot - identity
check "a run that creates no token does not ask for the rule" rc_is 0
cp "$work/merge-rule.py" "$root/merge-rule.py"

new_run no-token host-fresh
with_bao
boot - identity
check "no token on stdin: refused before any change" [ "$rc" -eq 2 -a -z "$(mutating)" ]

# ---- 5. idempotent; verify; rotate -----------------------------------------------------------------------------------
new_run again host-applied
with_bao
boot - identity
check "identity again on a bootstrapped host: exit 0, no change, no token asked for" [ "$rc" -eq 0 -a -z "$(mutating)" -a "$(bao_requests)" = 0 ]
check "identity again: says the tokens are not minted again" out_has "exists and is not minted again"

new_run verify-ok host-applied
without_bao
boot - verify
check "verify on a bootstrapped host: exit 0, read-only, needs no OpenBao" [ "$rc" -eq 0 -a -z "$(mutating)" ]
check "verify: reads each token's effective permissions" [ "$(grep -c '^pveum user token permissions ' "$run/calls")" = 4 ]

cp -r "$sample/host-applied" "$sample/host-drifted"
drifted_acl=$(printf '%s' "get /access/acl --output-format json" | sed 's/[^A-Za-z0-9]/_/g')
"$PY" - "$sample/host-drifted/$drifted_acl.json" <<'PYEOF'
import json, sys
rows = json.load(open(sys.argv[1], encoding="utf-8"))
rows.append({"path": "/vms/4001", "type": "token", "ugid": "relay-vm@pve!agent", "roleid": "RelayAgentVmPool", "propagate": 0})
json.dump(rows, open(sys.argv[1], "w", encoding="utf-8"))
PYEOF
new_run verify-drift host-drifted
boot - verify
check "verify names an ACL row outside the plan and exits 1" [ "$rc" -eq 1 -a -z "$(mutating)" ]
check "verify: the difference is printed" out_has "DIFFERS: token relay-vm@pve!agent: ACL RelayAgentVmPool on /vms/4001 is not in the plan"

new_run verify-new host-fresh
boot - verify
check "verify on a host that was never bootstrapped: exit 1" rc_is 1
check "verify on a host that was never bootstrapped: names what is missing" out_has "DIFFERS: user relay-iac-vm@pve is missing"

new_run rotate-same host-applied
with_bao
boot "$CLUSTER_CANARY" rotate iac-vm
check "rotate with an unchanged token id: refused, no change" [ "$rc" -eq 2 -a -z "$(mutating)" ]
check "rotate: says the id must change by pull request" out_has "A rotation mints a NEW token id"

new_run preflight host-fresh
with_bao
boot - preflight
check "preflight on a sound host: exit 0, read-only" [ "$rc" -eq 0 -a -z "$(mutating)" ]
check "preflight: prints what it measured" out_has "READING: ai-node3: memory 34816 MiB available"
check "preflight: prints the public facts, so that the pull request can be compared" [ "$(grep -c '^FACT: ' "$out")" = 3 ]
check "preflight: the fingerprint is openssl's" out_has "$(openssl x509 -in "$pki/ca.crt" -noout -fingerprint -sha256 | cut -d= -f2 | tr -d ':' | tr 'A-F' 'a-f')"
check "preflight: writes nothing to OpenBao" [ "$(grep -c '/data/' "$baolog/requests.jsonl")" = 0 ]
check "preflight on a host whose kernel left no file about its options: says so, and does not refuse for it" out_has "for the table \`arp relay_agent_arp\` of the outer filter: not known"
check "preflight: sends no token" [ "$(grep -c '"token_header": ""' "$baolog/requests.jsonl")" = "$(bao_requests)" ]

mkdir -p "$root/boot"
printf 'CONFIG_NF_TABLES_BRIDGE=m\nCONFIG_NF_TABLES_ARP=y\n' >"$root/boot/config-$(uname -r)"
new_run preflight-kernel host-fresh
with_bao
boot - preflight
check "preflight on a kernel that has both kinds of tables: exit 0, and it shows them" [ "$rc" -eq 0 -a "$(grep -c '^READING: the kernel option CONFIG_NF_TABLES_[A-Z]* for the table .*: [my]$' "$out")" = 2 ]
printf 'CONFIG_NF_TABLES_BRIDGE=m\n# CONFIG_NF_TABLES_ARP is not set\n' >"$root/boot/config-$(uname -r)"
new_run preflight-kernel-without host-fresh
with_bao
boot - preflight
check "preflight on a kernel without tables of the family arp: exit 1, and it says so" [ "$rc" -eq 1 -a "$(grep -c "^REFUSED: this host's kernel was built without CONFIG_NF_TABLES_ARP" "$out")" = 1 ]
new_run identity-kernel-without host-fresh host-applied
with_bao
boot "$CLUSTER_CANARY" identity
check "identity on a kernel without tables of the family arp: refused before any change" [ "$rc" -eq 2 -a -z "$(mutating)" ]
rm -r "$root/boot"

cp -r "$sample/host-fresh" "$sample/host-overlap"
"$PY" - "$sample/host-overlap" <<'PYEOF'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1]) / "_json__4_route_show_table_all.json"
rows = json.loads(path.read_text(encoding="utf-8"))
path.write_text(json.dumps(rows + [{"dst": "172.31.253.0/25", "dev": "wg0"}]), encoding="utf-8")
PYEOF
new_run preflight-overlap host-overlap
with_bao
boot - preflight
check "preflight on a host with a route into an agent network: exit 1" rc_is 1
check "preflight: names the route" out_has "REFUSED: the agent network of ai-node3, 172.31.253.0/24, overlaps 172.31.253.0/25: route via wg0 on ai-node3"

# The public facts of the hosts: reported, never typed.
new_run facts host-applied
with_bao
boot "$CLUSTER_CANARY" host-facts
check "host-facts: exit 0, one write, the token checked first and revoked last, nothing changed on the host" [ "$rc" -eq 0 -a -z "$(mutating)" -a "$(grep -c '"path": "/v1/af/data/relay-agent-iac/host-facts"' "$baolog/requests.jsonl")" = 1 -a "$(grep -c '"path": "/v1/af/data/' "$baolog/requests.jsonl")" = 1 -a "$(tail -1 "$baolog/requests.jsonl" | grep -c revoke-self)" = 1 ]
check "host-facts: the canaries reached no argv, no environment, no output, no file" no_canary_outside_openbao
new_run facts-dry host-applied
with_bao
boot - --dry-run host-facts
check "host-facts dry run: exit 0, OpenBao not contacted" [ "$rc" -eq 0 -a "$(bao_requests)" = 0 ]
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 2 -config "$pki/ca.cnf" \
  -keyout "$pki/other-ca.key" -out "$pki/other-ca.crt" 2>/dev/null || abort "openssl could not make a second CA"
cp "$pki/other-ca.crt" "$root/etc/pve/pve-root-ca.pem"
new_run facts-other-ca host-fresh
with_bao
boot - preflight
check "preflight when the API answers with a certificate of another CA: exit 1, and it says so" [ "$rc" -eq 1 -a "$(grep -c "does not answer with a certificate of this cluster's CA" "$out")" = 1 ]
new_run facts-other-ca-identity host-fresh host-applied
with_bao
boot "$CLUSTER_CANARY" identity
check "identity when the API answers with a certificate of another CA: refused before any change" [ "$rc" -eq 2 -a -z "$(mutating)" -a "$(bao_requests)" = 0 ]
rm -f "$root/etc/pve/pve-root-ca.pem"
new_run facts-no-ca host-fresh
with_bao
boot - preflight
check "preflight without a CA file: exit 1" [ "$rc" -eq 1 ]
cp "$pki/ca.crt" "$root/etc/pve/pve-root-ca.pem"

# ---- 5b. a run that is cut off, and what is not this run's --------------------------------------------------------------
secret="${CLUSTER_CANARY:-$BAO_CANARY}"
home="$root/var/lib/relay-agent-bootstrap"
one="relay-iac-vm@pve" # the first token of the plan: relay-iac-vm@pve!iac
kv_writes() { grep '"path": "/v1/af/data/' "$baolog/requests.jsonl" | grep -c -v '/relay-agent-iac/host-facts"'; }

new_run cut-off host-fresh host-applied
with_bao
: >"$run/cut-off"
boot "$secret" identity
check "killed right after a token was made: nothing was delivered" [ "$rc" -eq 137 -a "$(kv_writes)" = 0 ]
check "killed right after a token was made: its name and its end date are on the disk, and no secret" [ "$(cat "$home/pending.$one.iac.json")" = "{\"token\": \"$one!iac\", \"expire\": $(sed -n "s/^pveum user token add $one iac .*--expire \([0-9]*\) .*/\1/p" "$run/calls")}" ]
flock -w 60 "$root/run/relay-agent-bootstrap.lock" true || abort "the lock of the run that was killed is still held"
check "killed right after a token was made: no secret is in what it left behind" no_canary_outside_openbao
rm -rf "${work:?}"/tmp/*
mv "$run/calls" "$run/calls.before"
grep '^pveum user token add ' "$run/calls.before" >"$run/calls" # the token is on the host
boot "$secret" identity
sed -i 1d "$run/calls"
check "the same command again: exit 0, and the read-back verifies" rc_is 0
check "the same command again: that token is replaced and delivered, and no other one" [ "$(mutating | head -1)" = "pveum user token remove $one iac" -a "$(mutating | grep -c '^pveum user token')" = 2 -a "$(kv_writes)" = 1 ]
check "the same command again: the record is gone after the delivery" [ -z "$(ls "$home" | grep pending)" ]
check "the same command again: the canaries reached no argv, no environment, no output, no file" no_canary_outside_openbao

# The time is up while a delivery is on its way: the script alone is told, and hears it when the delivery is over.
time_is_up() { # time_is_up NAME [fail-kv]
  new_run "$1" host-fresh host-applied
  [ -z "${2:-}" ] || : >"$baolog/$2"
  while_it_is_delivered TERM:alone
}
while_it_is_delivered() { # while_it_is_delivered WHAT: what cut-off.py does to an `identity` while its first token is on its way
  with_bao
  : >"$baolog/hold-kv"
  printf '%s\n%s\n' "$FORGE_CANARY" "$secret" | "$PY" "$work/cut-off.py" "$1" "$out" "$baolog" "$work/tmp" "$root" "$script" "$sample"
  rc=$?
}
time_is_up time-is-up-delivered
check "told to stop, and then OpenBao confirms the token: exit 143, and no token is removed" [ "$rc" -eq 143 -a "$(kv_writes)" = 1 -a "$(mutating | grep -c '^pveum user token add')" = 1 -a "$(mutating | grep -c '^pveum user token remove')" = 0 ]
check "told to stop, and then OpenBao confirms the token: says that it stays, and not that it was not delivered" [ "$(grep -c "the token $one!iac was delivered" "$out")" = 1 -a "$(grep -c 'not delivered' "$out")" = 0 ]
check "told to stop, and then OpenBao confirms the token: the login is given back, and no file is left" [ "$(tail -1 "$baolog/requests.jsonl" | grep -c revoke-self)" = 1 -a -z "$(ls -A "$work/tmp")" ]
mv "$run/calls" "$run/calls.before"
grep '^pveum user token add ' "$run/calls.before" >"$run/calls" # the token is on the host
boot "$secret" identity
check "the same command after that: exit 0, and OpenBao has the token that is on the host" [ "$rc" -eq 0 -a "$(kv_writes)" = 2 -a "$(mutating | grep '^pveum user token' | tail -1 | cut -d' ' -f4)" = add -a -z "$(ls "$home" | grep pending)" ]
time_is_up time-is-up-refused fail-kv
check "told to stop, and then OpenBao does not take the token: exit 143, and the token is removed" [ "$rc" -eq 143 -a "$(kv_writes)" = 1 -a "$(mutating | tail -1)" = "pveum user token remove $one iac" ]
new_run second-not-delivered host-fresh host-applied
with_bao
echo relay-agent-iac/pve-sdn >"$baolog/fail-kv"
boot "$secret" identity
made="$(mutating | sed -n 's/^pveum user token add \([^ ]* [^ ]*\) .*/\1/p' | tail -1)"
check "the first token is delivered and the second one is not: exit 3, and the second one alone is removed" [ "$rc" -eq 3 -a "$(kv_writes)" = 2 -a "$made" != "$one iac" -a "$(mutating | grep '^pveum user token remove')" = "pveum user token remove $made" ]
new_run no-mark host-fresh host-applied
while_it_is_delivered NO-MARK
check "a delivered token whose mark cannot be written: that is what happened here, once" [ "$(grep -c '/delivered: No such file or directory$' "$out")" = 1 ]
check "a delivered token whose mark cannot be written: exit 0, each token is delivered, none is removed, and no record is left" [ "$rc" -eq 0 -a "$(kv_writes)" = "$(mutating | grep -c '^pveum user token add')" -a "$(mutating | grep -c '^pveum user token remove')" = 0 -a -z "$(compgen -G "$home/pending.*")" ]

new_run mint-refused host-fresh host-applied
with_bao
: >"$run/mint-refused"
boot "$secret" identity
check "a token of that name that this run did not make: exit 3, and it is not removed" [ "$rc" -eq 3 -a "$(mutating | grep -c '^pveum user token remove')" = 0 ]
boot "$secret" identity
check "the same command again: refused, because that token is not the recorded one" [ "$rc" -eq 2 -a "$(grep -c 'is left alone' "$out")" -ge 1 ]

new_run grant-fails host-fresh host-applied
with_bao
: >"$run/grant-fails"
boot "$secret" identity
check "a token that does not get its rights: exit 3, not delivered, and removed" [ "$rc" -eq 3 -a "$(kv_writes)" = 0 -a "$(mutating | tail -1)" = "pveum user token remove $one iac" ]

new_run no-record host-fresh host-applied
with_bao
mkdir -p "$home/pending.$one.iac.json"
boot "$secret" identity
check "a token that cannot be recorded first: exit 3, not made" [ "$rc" -eq 3 -a "$(mutating | grep -c '^pveum user token')" = 0 ]
new_run no-next-id-record host-fresh host-applied
with_bao
mv "$home/next-id.saved.json" "$work/next-id.kept" # the teardown below needs it
mkdir "$home/next-id.saved.json"
boot "$secret" identity
rm -r "$home/next-id.saved.json"
mv "$work/next-id.kept" "$home/next-id.saved.json"
check "a next-id range that cannot be recorded first: exit 3, not changed" [ "$rc" -eq 3 -a "$(mutating | grep -c '/cluster/options')" = 0 ]

new_run second-run host-fresh host-applied
with_bao
mkdir -p "$root/run"
exec 8>>"$root/run/relay-agent-bootstrap.lock"
flock -n 8 || abort "the lock is held"
boot "$secret" identity
check "while another run is under way: refused, nothing called" [ "$rc" -eq 2 -a ! -s "$run/calls" ]
exec 8>&-

new_run holds-something host-fresh host-applied
with_bao
: >"$run/holds-something"
boot "$secret" identity
check "an image volume that holds something, whatever lsblk said: exit 3, not formatted" [ "$rc" -eq 3 -a "$(mutating | tail -1)" = "blkid -p /dev/samplestore/image" ]

# The terminal goes away right after a token was made, and OpenBao does not take it: nothing can be printed any more.
new_run no-terminal host-fresh host-applied
with_bao
: >"$baolog/fail-kv"
: >"$run/mint-waits"
printf '%s\n%s\n' "$FORGE_CANARY" "$secret" | env TMPDIR="$work/tmp" RELAY_AGENT_BOOTSTRAP_TEST_ROOT="$root" bash "$script" \
  --identity "$sample/identity.yaml" --vnets "$sample/vnets.yaml" --site "$sample/site.yaml" identity 2>&1 | sed '/^+ pveum user token add/q' >"$out"
rm -f "$baolog/fail-kv"
check "a terminal that is gone: the token is removed all the same" [ "$(mutating | tail -1)" = "pveum user token remove $one iac" ]
check "a terminal that is gone: the login to OpenBao is ended all the same" [ "$(tail -1 "$baolog/requests.jsonl" | grep -c revoke-self)" = 1 ]

new_run unmapped host-unmapped host-applied
with_bao
: >"$run/maps"
boot - identity
check "a store that is there and not mapped: it is mapped, read, and nothing in it is made again" [ "$rc" -eq 0 -a "$(mutating)" = "systemctl reload-or-restart relay-agent-store.service" ]
new_run unmapped-stays host-unmapped
with_bao
boot - identity
check "a store that still cannot be read then: exit 3, nothing made in it" [ "$rc" -eq 3 -a "$(mutating | sort -u)" = "systemctl reload-or-restart relay-agent-store.service" ]

# ---- 6. host ---------------------------------------------------------------------------------------------------------
fp=$(tr -d '\r\n' <"$sample/release.pub.fingerprint")
# The key is the one the checkout pins, docs/keys/relay-agent-host-release.pub, which committed-release.pub stands for.
new_run host-no-committed-key host-fresh
boot - --expect-fingerprint "$fp" host
check "host while the repository pins no key: refused, nothing called, nothing pinned" [ "$rc" -eq 2 -a ! -s "$run/calls" -a ! -e "$root/etc/relay-agent-host" ]
check "host while the repository pins no key: says which pull request is missing" out_has "this checkout pins no release key"
new_run host-key-by-option host-fresh
boot - --release-key "$sample/release.pub" --expect-fingerprint "$fp" host
check "host: no option names a key file" [ "$rc" -eq 2 -a ! -s "$run/calls" -a "$(grep -c 'unknown option --release-key' "$out")" = 1 ]
cp "$sample/release.pub" "$root/committed-release.pub"
# The quorum, then the edge, and nothing after them.
quorum_is_the_end() {
  [ "$(sed -n '/^---- pvecm status ----$/,/^---- edge smoke, from this host ----$/p' "$out" | sed 's/  */ /g')" = "$(printf '%s\n' \
    '---- pvecm status ----' 'Quorum information' 'Quorate: Yes' '---- pvecm status: end ----' '---- edge smoke, from this host ----')" ] \
    && [ "$(tail -1 "$out")" = "---- edge smoke: end ----" ]
}
edge_is_right() { [ "$(tail -2 "$out" | head -1)" = "all passed" ]; }
edge_is_not_as_expected() { [ "$(tail -2 "$out" | head -1 | cut -d, -f1)" = "THE EDGE DID NOT ANSWER THIS HOST AS ITS REGISTRY SAYS" ]; }
# What the script asks about the packages PACKAGE..., and what it would do. openssl is on this host.
apt_simulate="apt-get --simulate -o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache= -o Dir::Log::Planner= -o Dir::Log::Solver= install -y --no-install-recommends"
apt_install="apt-get install -y --no-install-recommends"
dpkg_asked() { local name; for name in "$@"; do printf 'dpkg-query -W -f=${db:Status-Status}\\n %s\n' "$name"; done; }
apt_said() { sed -n '/^---- what apt said (exit /,/^---- what apt said: end ----$/p' "$out" | sed '1d;$d'; }
new_run host-dry host-fresh
boot - --dry-run host
check "host dry run: exit 0" rc_is 0
{ dpkg_asked git openssl ansible-core; printf '%s\n' "$apt_simulate git ansible-core" "pvecm status"; } >"$run/expected"
check "host dry run: only reads, and apt is asked, without a renewal of its lists, for what is missing" diff -u "$run/expected" "$run/calls"
check "host dry run: shows what apt would install, with its version" [ "$(sed -n 's/^apt: would install \(.*\)$/\1/p' "$out")" = "$(printf '%s 1:2.3-4+deb13u1\n' git ansible-core)" ]
check "host dry run: says that the package lists are as they were" out_has "with the package lists as they are on this host"
check "host dry run: says which package is there already" out_has "package openssl: this host has it, so it is not asked for"
check "host dry run: prints the key's fingerprint" out_has "SHA-256 fingerprint: $fp"
check "host dry run: the quorum and the edge are what it ends with" quorum_is_the_end
check "host dry run: the edge answered as its registry says" edge_is_right
check "host dry run: every check of the edge was made, once" [ "$(wc -l <"$run/curl")" = "$(wc -l <"$STUB_EDGE")" ]
check "host dry run: the edge was only read" edge_was_only_read
check "host dry run: wrote nothing" [ ! -e "$root/etc/relay-agent-host" ]
# A host that has no python3-yaml, which the plan is read with. A dry run does not install it.
mkdir -p "$work/no-yaml"
echo 'raise ModuleNotFoundError("stand-in: no yaml here")' >"$work/no-yaml/yaml.py"
new_run host-dry-no-yaml host-fresh
PYTHONPATH="$work/no-yaml" boot - --dry-run host
{ dpkg_asked python3-yaml; echo "$apt_simulate python3-yaml"; dpkg_asked git openssl ansible-core; printf '%s\n' "$apt_simulate git ansible-core" "pvecm status"; } >"$run/expected"
check "host dry run without python3-yaml: exit 0" rc_is 0
check "host dry run without python3-yaml: only reads, and apt is asked about both installs" diff -u "$run/expected" "$run/calls"
check "host dry run without python3-yaml: says that the rest cannot be shown before, and sends nobody into the real run" [ "$(grep -c 'cannot be shown before' "$out")" = 1 -a "$(grep -c 'run .host. first' "$out")" = 0 ]
check "host dry run without python3-yaml: the edge is not asked, and it says why" [ ! -e "$run/curl" -a "$(grep -c 'THE EDGE WAS NOT ASKED: this host has no python3-yaml' "$out")" = 1 ]
sed -n '/ and later, after its checks, /q;s/^DRY-RUN: \(apt-get .*\)$/\1/p' "$out" >"$work/dry-no-yaml"
new_run host-no-yaml host-fresh
PYTHONPATH="$work/no-yaml" boot - --expect-fingerprint "$fp" host
check "host without python3-yaml: a real run begins with what the dry run said, and ends with the quorum" [ "$(wc -l <"$work/dry-no-yaml")" = 3 -a "$(cat "$run/calls")" = "$(dpkg_asked python3-yaml; cat "$work/dry-no-yaml"; echo "pvecm status")" ]
new_run host-yaml-fails host-fresh
: >"$run/apt-get-fails"
PYTHONPATH="$work/no-yaml" boot - --expect-fingerprint "$fp" host
check "host whose first package fails: exit 3, and the quorum all the same" [ "$rc" -eq 3 -a "$(tail -1 "$run/calls")" = "pvecm status" ]

# A package that the host has is never upgraded and never removed, and what cannot be read is a no: for python3-yaml and for the others.
apt_answer() { # apt_answer CASE PACKAGE...: what apt says about them in this case
  local case=$1 upgraded=0 removed=0
  shift
  case $case in
    unreadable) echo "This apt speaks another language"; return ;;
    upgrade) upgraded=1 ;;
    removal) removed=1 ;;
  esac
  echo "$upgraded upgraded, $# newly installed, $removed to remove and 7 not upgraded."
  [ "$case" != upgrade ] || echo "Inst libssl3t64 [3.5.4-1~deb13u1] (3.5.4-1~deb13u2 stand-in:13/stable [amd64])"
  [ "$case" != removal ] || echo "Remv pve-manager [9.2.2]"
  printf 'Inst %s (1.0 stand-in:13/stable [amd64])\n' "$@"
  [ "$case" != failed ] || echo "E: the rest reads well, and apt ends with 100"
}
for place in python3-yaml others; do
  if [ "$place" = others ]; then path="" missing=(git ansible-core); else path="$work/no-yaml" missing=(python3-yaml); fi
  for case in upgrade removal unreadable failed; do
    case $case in
      upgrade) names="apt: WOULD CHANGE libssl3t64, which this host has: 3.5.4-1~deb13u1 -> 3.5.4-1~deb13u2" ;;
      removal) names="apt: WOULD REMOVE pve-manager, which this host has: 9.2.2" ;;
      unreadable) names="This apt speaks another language" ;;
      failed) names="E: the rest reads well, and apt ends with 100" ;;
    esac
    new_run "host-dry-apt-$place-$case" host-fresh
    apt_answer "$case" "${missing[@]}" >"$run/apt-says"
    [ "$case" != failed ] || : >"$run/apt-ends-with-100"
    PYTHONPATH="$path" boot - --dry-run host
    check "host dry run, $place, $case: exit 2, nothing is changed, and it says that a real run would stop" [ "$rc" -eq 2 -a -z "$(mutating)" -a "$(grep -c '^REFUSED: a real run would stop at its packages' "$out")" = 1 ]
    check "host dry run, $place, $case: names it, and shows all that apt said" [ "$(grep -c -x -F -- "$names" "$out")" -ge 1 -a "$(apt_said | head -"$(wc -l <"$run/apt-says")")" = "$(cat "$run/apt-says")" ]
    check "host dry run, $place, $case: does not show an install" [ "$(grep -c -x -F "DRY-RUN: $apt_install ${missing[*]}" "$out")" = 0 ]
    check "host dry run, $place, $case: the rest is shown all the same" [ "$(grep -c -x 'DRY-RUN: nothing was changed' "$out")" = 1 ]
    check "host dry run, $place, $case: and the quorum and the edge" quorum_is_the_end
    new_run "host-apt-$place-$case" host-fresh
    cp "$work/run.host-dry-apt-$place-$case"/apt-* "$run/"
    PYTHONPATH="$path" boot - --expect-fingerprint "$fp" host
    check "host, $place, $case: exit 3, apt is asked after the renewal of its lists, and nothing is installed" [ "$rc" -eq 3 -a "$(grep '^apt-get ' "$run/calls")" = "$(printf '%s\n' "apt-get update" "$apt_simulate ${missing[*]}")" ]
    check "host, $place, $case: names it, and shows all that apt said" [ "$(grep -c -x -F -- "$names" "$out")" -ge 1 -a "$(apt_said)" = "$(cat "$run/apt-says")" ]
    check "host, $place, $case: says what was not installed" [ "$(grep -c "^REFUSED: NOT installed: ${missing[*]}\. For them apt would change" "$out")" = 1 ]
    check "host, $place, $case: no key is pinned, and nothing is started" [ ! -e "$root/etc/relay-agent-host" -a "$(grep -c -E '^(ansible-playbook|systemctl) ' "$run/calls")" = 0 ]
  done
done
new_run host-dpkg-unreadable host-fresh
echo half-configured >"$run/dpkg-says"
boot - --expect-fingerprint "$fp" host
check "host whose dpkg does not say that a package is there or missing: exit 2, apt is not called, and it says what dpkg said" [ "$rc" -eq 2 -a "$(grep -c '^apt-get ' "$run/calls")" = 0 -a "$(grep -c '^REFUSED: dpkg does not say whether this host has the package git (exit 0: half-configured' "$out")" = 1 ]

new_run host-nofp host-fresh
boot - host
check "host without --expect-fingerprint: refused, nothing called, nothing pinned" [ "$rc" -eq 2 -a ! -s "$run/calls" -a ! -e "$root/etc/relay-agent-host" ]

new_run host-wrongfp host-fresh
boot - --expect-fingerprint "${fp%?}0" host
check "host with another fingerprint: refused, nothing called, nothing pinned" [ "$rc" -eq 2 -a ! -s "$run/calls" -a ! -e "$root/etc/relay-agent-host" ]

new_run host host-fresh
boot - --expect-fingerprint "$fp" host
check "host: exit 0" rc_is 0
cat >"$run/expected" <<EOF
ip -json -4 address show
ip -json -4 route show table all
$(dpkg_asked git openssl ansible-core)
apt-get update
$apt_simulate git ansible-core
$apt_install git ansible-core
ansible-playbook -i inventory/hosts.yml -l $(hostname) -c local -e relay_agent_host_phase=bootstrap ansible/relay-agent-host.yml
systemctl start relay-agent-host-pull.service
pvecm status
EOF
check "host: the exact ordered command list" diff -u "$run/expected" "$run/calls"
check "host: the quorum and the edge are what it ends with, for whoever decides about the next host" quorum_is_the_end
check "host: the edge answered as its registry says" edge_is_right
check "host: the edge was only read" edge_was_only_read
check "host: the key is pinned, byte for byte" cmp -s "$sample/release.pub" "$root/etc/relay-agent-host/release.pub"
check "host: source.json holds the mirror and the tag pattern, nothing else" "$PY" -c '
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
sys.exit(0 if doc == {"mirror_url": "https://github.com/cchifor/ailab.git", "tag_pattern": "^sample-host-v([1-9][0-9]*)$"} else 1)
' "$root/etc/relay-agent-host/source.json"
check "host: apt ran without prompts" grep -q '^DEBIAN_FRONTEND=noninteractive$' "$run/env"
check "host: what changes the host does not have the run's lock, as a program that only reads does" [ "$(grep -c -E '^(apt-get (update|install)|ansible-playbook|systemctl)( |$)' "$run/has-the-lock")" = 0 -a "$(grep -c -x 'pvecm status' "$run/has-the-lock")" = 1 ]
check "host: what is read from apt is asked for in no language of the host" [ "$(sed -n '/^== apt-get --simulate /,/^== /p' "$run/env" | grep -c '^LC_ALL=C$')" = 1 ]
new_run host-packages-there host-fresh
STUB_INSTALLED="git openssl ansible-core" boot - --expect-fingerprint "$fp" host
check "host that has every package: exit 0, apt is not called at all, and the run goes on" [ "$rc" -eq 0 -a "$(grep -c '^apt-get ' "$run/calls")" = 0 -a "$(grep -c '^systemctl start relay-agent-host-pull.service$' "$run/calls")" = 1 ]
check "host that has every package: the quorum and the edge are what it ends with" quorum_is_the_end
new_run host-pull-fails host-fresh
: >"$run/systemctl-fails"
boot - --expect-fingerprint "$fp" host
check "host whose first pull fails: exit 3, and the quorum all the same" [ "$rc" -eq 3 -a "$(tail -1 "$run/calls")" = "pvecm status" ]
check "host whose first pull fails: the quorum is the end of it" quorum_is_the_end
# The read is for a person and decides nothing.
new_run host-no-quorum-read host-fresh
: >"$run/pvecm-fails"
boot - --expect-fingerprint "$fp" host
check "host when pvecm status fails: exit 0 all the same" rc_is 0
check "host when pvecm status fails: says so, with what pvecm said" [ "$(grep -c 'cannot initialize the quorum service' "$out")" = 1 -a "$(grep -c 'pvecm status COULD NOT BE READ' "$out")" = 1 ]
: >"$run/systemctl-fails"
: >"$run/edge-is-silent"
boot - --expect-fingerprint "$fp" host
check "host when all three fail: the exit is that of the pull" rc_is 3
new_run host-no-quorum host-fresh
: >"$run/pvecm-no-quorum"
boot - --expect-fingerprint "$fp" host
check "host while the cluster has no quorum: exit 0 all the same" rc_is 0
check "host while the cluster has no quorum: that stands there, and nothing says that it could not be read" [ "$(grep -c '^Quorate:  *No$' "$out")" = 1 -a "$(grep -c 'COULD NOT BE READ' "$out")" = 0 ]
new_run host-silent-quorum host-fresh
: >"$run/pvecm-says-nothing"
boot - --dry-run host
check "host when pvecm status ends well and says nothing: that is no answer, and it says so" [ "$rc" -eq 0 -a "$(grep -c 'pvecm status COULD NOT BE READ (exit 0)' "$out")" = 1 ]
new_run host-silent-edge host-fresh
: >"$run/edge-is-silent"
boot - --expect-fingerprint "$fp" host
check "host when the edge does not answer: exit 0 all the same" rc_is 0
check "host when the edge does not answer: names every check that got nothing" [ "$(grep -c '^FAIL ' "$out")" = "$(wc -l <"$STUB_EDGE")" ]
check "host when the edge does not answer: that is what it ends with" edge_is_not_as_expected
new_run host-open-edge host-fresh
: >"$run/edge-lets-everybody-in"
boot - --expect-fingerprint "$fp" host
check "host when the edge lets this host in everywhere: exit 0 all the same" rc_is 0
check "host when the edge lets this host in everywhere: names what should be refused" [ "$(grep -c '^FAIL .* got 200 want 403$' "$out")" -gt 0 ]
check "host when the edge lets this host in everywhere: that is what it ends with" edge_is_not_as_expected
mkdir -p "$work/no-checks"
printf 'import os, sys\nif any(word.endswith("edge/smoke.py") for word in sys.orig_argv): os._exit(5)\n' >"$work/no-checks/sitecustomize.py"
new_run host-no-checks host-fresh
PYTHONPATH="$work/no-checks" boot - --expect-fingerprint "$fp" host
check "host when there are no checks of the edge: exit 0, nobody is asked, and it says so" \
  [ "$rc" -eq 0 -a ! -e "$run/curl" -a "$(grep -c 'THE EDGE WAS NOT ASKED: scripts/edge/smoke.py gave no checks' "$out")" = 1 ]
echo 'command() { [ "$*" != "-v curl" ] || return 1; builtin command "$@"; }' >"$work/no-curl"
new_run host-no-curl host-fresh
BASH_ENV="$work/no-curl" boot - --dry-run host
check "host that has no curl: exit 0, nobody is asked, and it says so" \
  [ "$rc" -eq 0 -a ! -e "$run/curl" -a "$(grep -c 'THE EDGE WAS NOT ASKED: this host has no curl' "$out")" = 1 ]
check "host that has no curl: the quorum is there all the same" quorum_is_the_end
# What asks the edge is over in 65 s. A run that was at work for so long that this could take the time of its end does not ask.
new_run host-late host-fresh
env SECONDS=1650 TMPDIR="$work/tmp" RELAY_AGENT_BOOTSTRAP_TEST_ROOT="$root" bash "$script" --identity "$sample/identity.yaml" \
  --vnets "$sample/vnets.yaml" --site "$sample/site.yaml" --expect-fingerprint "$fp" host >"$out" 2>&1 </dev/null
rc=$?
check "host that ends when its time is nearly up: exit 0, nobody is asked, and it says why" \
  [ "$rc" -eq 0 -a ! -e "$run/curl" -a "$(grep -c '^THE EDGE WAS NOT ASKED: this run has taken 16[5-9][0-9] s, ' "$out")" = 1 ]
check "host that ends when its time is nearly up: the quorum is there all the same" quorum_is_the_end
cat >"$work/time-is-up.py" <<'PYEOF'
"""Runs `host`, waits until it asks the edge, and gives the script alone a TERM, as the shell around it does when the time is up."""
import os, pathlib, signal, subprocess, sys, time
out, log, tmp, root, script, sample, fingerprint = sys.argv[1:]
with open(out, "wb") as sink:
    child = subprocess.Popen(["bash", script, "--identity", f"{sample}/identity.yaml", "--vnets", f"{sample}/vnets.yaml", "--site",
                              f"{sample}/site.yaml", "--expect-fingerprint", fingerprint, "host"], stdin=subprocess.DEVNULL, stdout=sink, stderr=sink,
                             env={**os.environ, "TMPDIR": tmp, "RELAY_AGENT_BOOTSTRAP_TEST_ROOT": root})
end = time.time() + 60
while time.time() < end and not pathlib.Path(log, "curl").exists():
    time.sleep(0.05)
child.send_signal(signal.SIGTERM)
time.sleep(0.5)
pathlib.Path(log, "hold-edge").unlink()
sys.exit(child.wait(timeout=60) % 256)
PYEOF
new_run host-time-is-up-at-the-edge host-fresh
: >"$run/hold-edge"
"$PY" "$work/time-is-up.py" "$out" "$run" "$work/tmp" "$root" "$script" "$sample" "$fp"
rc=$?
check "host that is told to stop while it asks the edge: the work was done, so exit 0" rc_is 0
check "host that is told to stop while it asks the edge: it shows what it has to show" edge_is_right
check "host that is told to stop while it asks the edge: no file is left" tmp_is_clean
sed 's/^  other_hosts: .*/  other_hosts: nothing/' "$sample/identity.yaml" >"$work/nothing.yaml"
export STUB_HOSTNAME=ai-node1
new_run host-elsewhere-not-allowed host-fresh
boot - --identity "$work/nothing.yaml" --expect-fingerprint "$fp" host
check "host on another host while other_hosts is nothing: refused, nothing called" [ "$rc" -eq 2 -a ! -s "$run/calls" ]
check "host on another host while other_hosts is nothing: names the switch" out_has "host_pull.other_hosts"
new_run host-elsewhere host-fresh
boot - --expect-fingerprint "$fp" --dry-run host
check "host on another host while other_hosts is guard: goes on" rc_is 0
unset STUB_HOSTNAME
new_run host-overlap host-overlap
boot - --expect-fingerprint "$fp" host
check "host whose routes meet an agent network: refused before any change" [ "$rc" -eq 2 -a -z "$(mutating)" ]
# Without the option the vault is asked, not the forge: the newest version of the key it signs with.
transit_key() { # transit_key PEM_FILE...: version 1, 2, ...
  "$PY" - "$baolog/transit-key.json" "$@" <<'PYEOF'
import json, sys
keys = {str(n): {"public_key": open(name, encoding="ascii").read()} for n, name in enumerate(sys.argv[2:], 1)}
json.dump({"type": "ecdsa-p256", "exportable": False, "latest_version": len(keys), "keys": keys}, open(sys.argv[1], "w"))
PYEOF
}
openssl ecparam -name prime256v1 -genkey -noout -out "$work/stranger.key" 2>/dev/null && openssl pkey -in "$work/stranger.key" -pubout -out "$work/stranger.pub" 2>/dev/null
[ -s "$work/stranger.pub" ] || abort "openssl could not make a third key"
only_the_key_was_read() { # the login, then one read with what it gave
  [ "$(bao_requests)" = 2 ] && sed -n 1p "$baolog/requests.jsonl" | grep -q '"path": "/v1/auth/kubernetes/login".*relay-agent-release-key-read' &&
    sed -n 2p "$baolog/requests.jsonl" | grep '"method": "GET", "path": "/v1/transit/keys/relay-agent-host-release"' | grep -q -F "$KEY_CANARY"
}
rm -rf "$root/etc/relay-agent-host"
new_run host-bao-forbidden host-fresh
with_bao
boot "$CLUSTER_CANARY" host
check "host whose token may not read the key: refused, nothing called, nothing pinned" [ "$rc" -eq 2 -a ! -s "$run/calls" -a ! -e "$root/etc/relay-agent-host" ]
transit_key "$sample/release.pub" "$work/stranger.pub"
new_run host-bao-other host-fresh
with_bao
boot "$CLUSTER_CANARY" host
check "host while OpenBao signs with another key: refused, nothing called, nothing pinned" [ "$rc" -eq 2 -a ! -s "$run/calls" -a ! -e "$root/etc/relay-agent-host" ]
check "host while OpenBao signs with another key: says so, and prints both fingerprints" [ "$(grep -c 'OpenBao signs with ANOTHER key' "$out")" = 1 -a "$(grep -c "^SHA-256 fingerprint of the key" "$out")" = 2 ]
transit_key "$work/stranger.pub" "$sample/release.pub"
new_run host-bao-notoken host-fresh
with_bao
boot - host
check "host without a token and without the option: refused, OpenBao got no token" [ "$rc" -eq 2 -a ! -s "$run/calls" -a "$(grep -c transit "$baolog/requests.jsonl")" = 0 ]
new_run host-bao host-fresh
with_bao
boot "$CLUSTER_CANARY"$'\n'"what is left of standard input" host
check "host with the token: exit 0, the key is pinned, no fingerprint was typed" [ "$rc" -eq 0 -a "$(cmp "$sample/release.pub" "$root/etc/relay-agent-host/release.pub" && echo same)" = same ]
check "host with the token: no command after it has what is left of standard input" [ ! -e "$run/was-given-a-line" -a "$(grep -c '^ansible-playbook ' "$run/calls")" = 1 ]
check "host with the token: a login and one request with it, the read of the key" only_the_key_was_read
check "host with the token: the canaries reached no argv, no environment, no output, no file" no_canary_outside_openbao
new_run host-bao-closed host-fresh
with_bao
rm -rf "$root/etc/relay-agent-host"
: >"$baolog/closed"
boot "$CLUSTER_CANARY" host
check "host while the two logins are closed: refused, nothing called, nothing pinned" [ "$rc" -eq 2 -a ! -s "$run/calls" -a ! -e "$root/etc/relay-agent-host" ]
check "host while the two logins are closed: says what opens them" out_has "bootstrap_login.open_until"
new_run host-bao-wide host-fresh
with_bao
: >"$baolog/wide"
boot "$CLUSTER_CANARY" host
check "host whose login holds a second policy: refused, given back, nothing pinned" [ "$rc" -eq 2 -a ! -e "$root/etc/relay-agent-host" -a "$(tail -1 "$baolog/requests.jsonl" | grep -c revoke-self)" = 1 -a "$(grep -c transit "$baolog/requests.jsonl")" = 0 ]
new_run host-bao-away host-fresh
rm -rf "$root/etc/relay-agent-host"
export RELAY_AGENT_OPENBAO_ADDR=https://127.0.0.1:1 RELAY_AGENT_OPENBAO_CA="$pki/ca.crt"
boot "$CLUSTER_CANARY" host
check "host while OpenBao does not answer: refused, nothing called, nothing pinned" [ "$rc" -eq 2 -a ! -s "$run/calls" -a ! -e "$root/etc/relay-agent-host" ]
without_bao
new_run host-by-option host-fresh
boot - --expect-fingerprint "$fp" host
check "host while OpenBao does not answer: the option is the way that is left" rc_is 0
rm -f "$baolog/transit-key.json"
check "host: no private key and no token is on the host" [ "$(ls "$root/etc/relay-agent-host" | sort | tr '\n' ' ')" = "release.pub source.json " ]

openssl ecparam -name prime256v1 -genkey -noout -out "$work/other.key" 2>/dev/null && openssl pkey -in "$work/other.key" -pubout -out "$work/other.pub" 2>/dev/null
[ -s "$work/other.pub" ] || abort "openssl could not make a second key"
other_fp=$("$PY" "$repo/scripts/relay_agent_bootstrap_lib.py" fingerprint "$work/other.pub" | tr -d '\r\n')
cp "$work/other.pub" "$root/committed-release.pub" # a pull request replaced the key
new_run host-otherkey host-fresh
boot - --expect-fingerprint "$other_fp" host
check "host with another key than the pinned one: refused without --replace-key" [ "$rc" -eq 2 -a ! -s "$run/calls" ]
check "host: the pinned key is unchanged" cmp -s "$sample/release.pub" "$root/etc/relay-agent-host/release.pub"

new_run verify-host host-applied
boot - verify
check "verify prints the pinned key's fingerprint" out_has "pinned release key on this host: sha256:$fp"
new_run verify-broken-key host-applied
echo broken >"$root/etc/relay-agent-host/release.pub"
boot - verify
cp "$sample/release.pub" "$root/etc/relay-agent-host/release.pub"
check "verify on a host whose pinned key cannot be read: exit 1, and it says so" [ "$rc" -eq 1 -a "$(grep -c 'sha256:unreadable' "$out")" = 1 ]

# ---- 7. teardown -----------------------------------------------------------------------------------------------------
mkdir -p "$root/etc/systemd/system"
: >"$root/etc/systemd/system/relay-agent-host-pull.timer"
: >"$root/etc/systemd/system/relay-agent-host-pull.service"
# What the pull tells node_exporter, and a file of another program beside it.
metrics="$root/var/lib/prometheus/node-exporter"
mkdir -p "$metrics"
for name in relay_agent_host_pull relay_agent_host_network_change apt; do : >"$metrics/$name.prom"; done
pull_is_whole() { # the timer, the key and what the pull says are all there
  [ -f "$root/etc/systemd/system/relay-agent-host-pull.timer" ] && [ -f "$root/etc/relay-agent-host/release.pub" ] &&
    [ -f "$metrics/relay_agent_host_pull.prom" ] && [ -f "$metrics/relay_agent_host_network_change.prom" ]
}

new_run verify-elsewhere host-applied
export STUB_HOSTNAME=ai-node1
boot - verify
check "verify on another host: exit 0" [ "$rc" -eq 0 ]
check "verify on another host: reads no volume" bash -c "! grep -q '^lvs ' '$run/calls'"
check "verify on another host: says where the store is checked" out_has "the store is checked on ai-node3 only"
unset STUB_HOSTNAME

new_run teardown-dry host-applied
boot - --dry-run teardown
check "teardown dry run: exit 0, no mutating stand-in" [ "$rc" -eq 0 -a -z "$(mutating)" ]
check "teardown dry run: the timer, the key and what the pull says stay" pull_is_whole
check "teardown dry run: names what the pull says, before the key" [ "$(grep -n -m1 'relay_agent_host_pull.prom, .*relay_agent_host_network_change.prom$' "$out" | cut -d: -f1)" -lt "$(grep -n -m1 'release.pub' "$out" | cut -d: -f1)" ]

# What a release has to take away first, each alone, as a converge that was cut off can leave it: of every host role the file it
# writes first and what it removes last. The check of the VNet's DNS role is both: with it alone, the mask can still be there.
for left in etc/sysctl.d/90-relay-agent-vnet-ipv6.conf usr/local/sbin/relay-agent-outer-filter var/lib/relay-agent-outer-filter \
            usr/local/sbin/relay-agent-sdn-deadman.sh usr/local/sbin/relay-agent-sdn-guard etc/relay-agent-sdn-guard \
            var/lib/relay-agent-sdn-guard var/lib/prometheus/node-exporter/relay_agent_sdn_guard.prom \
            etc/systemd/system/relay-agent-vnet-dns.service usr/local/sbin/relay-agent-vnet-dns-check \
            etc/apt/apt.conf.d/52relay-agent-vnet-dns \
            usr/local/sbin/relay-agent-vm-deadline-stop etc/systemd/system/relay-agent-vm-deadline-stop.timer \
            etc/systemd/system/relay-agent-vm-deadline-stop.service usr/local/lib/relay-agent-vm-deadline-stop \
            var/lib/relay-agent-vm-deadline-stop; do
  mkdir -p "$root/${left%/*}"
  : >"$root/$left"
  new_run "teardown-blocked-${left##*/}" host-applied
  boot - teardown --host-only
  check "teardown with $left still there: exit 4, timer and key stay" [ "$rc" -eq 4 -a -z "$(mutating)" -a -f "$root/etc/relay-agent-host/release.pub" -a -f "$root/etc/systemd/system/relay-agent-host-pull.timer" ]
  check "teardown with $left still there: names it" out_has "$left"
  rm -f "$root/$left"
done

mkdir -p "$root/etc/relay-agent-outer"
: >"$root/etc/relay-agent-outer/relay-agent-outer.nft"
new_run teardown-blocked host-applied
boot - teardown --host-only
check "teardown while a host role is installed: exit 4, timer and key stay" [ "$rc" -eq 4 -a -z "$(mutating)" -a -f "$root/etc/relay-agent-host/release.pub" ]
rm -rf "$root/etc/relay-agent-outer"
new_run teardown-timer-stays host-applied
: >"$run/timer-stays"
boot - teardown --host-only
check "teardown while the timer cannot be stopped: exit 3, its unit and the key stay" [ "$rc" -eq 3 -a -f "$root/etc/systemd/system/relay-agent-host-pull.timer" -a -f "$root/etc/relay-agent-host/release.pub" ]
new_run teardown-pull-hangs host-applied
: >"$run/pull-hangs"
env SECONDS=1300 TMPDIR="$work/tmp" RELAY_AGENT_BOOTSTRAP_TEST_ROOT="$root" bash "$script" --identity "$sample/identity.yaml" \
  --vnets "$sample/vnets.yaml" --site "$sample/site.yaml" teardown --host-only >"$out" 2>&1 </dev/null
rc=$?
check "teardown while a pull goes on and the time is nearly up: exit 3, nothing was changed" [ "$rc" -eq 3 -a -z "$(mutating)" ]
check "teardown while a pull goes on and the time is nearly up: says so" out_has "a run of relay-agent-host-pull.service is going on, or systemd does not say"
check "teardown while a pull goes on and the time is nearly up: the timer, the key and what the pull says stay" pull_is_whole
new_run teardown-systemd-is-silent host-applied
: >"$run/systemd-is-silent"
boot - teardown --host-only
check "teardown while systemd does not say whether a pull goes on: exit 3, nothing was changed" [ "$rc" -eq 3 -a -z "$(mutating)" ]

# What cannot be removed: a directory in the place of the file. All that a teardown takes away is put back after each.
cp -r "$root/etc/relay-agent-host" "$work/etc.kept"
put_back() {
  rm -rf "$root/etc/relay-agent-host"
  cp -r "$work/etc.kept" "$root/etc/relay-agent-host"
  : >"$root/etc/systemd/system/relay-agent-host-pull.timer"
  : >"$root/etc/systemd/system/relay-agent-host-pull.service"
  for name in relay_agent_host_pull relay_agent_host_network_change; do : >"$metrics/$name.prom"; done
}
for stays in "$root/etc/systemd/system/relay-agent-host-pull.service" "$root/etc/relay-agent-host/release.pub"; do
  rm "$stays"
  mkdir "$stays"
  new_run "teardown-stays-${stays##*.}" host-applied
  boot - teardown --host-only
  check "teardown while ${stays##*/} cannot be removed: exit 3, it says what is left and what to do, and the key is there" \
    [ "$rc" -eq 3 -a "$(grep -c '^REFUSED: .* could not be removed\. .*Run the same command again$' "$out")" = 1 -a "$(grep -c 'are removed' "$out")" = 0 -a -e "$root/etc/relay-agent-host/release.pub" ]
  rmdir "$stays"
  put_back
done
# The last file that a teardown takes away: the same command again has to see that it is still there.
health="$root/etc/relay-agent-host/health.json"
rm -f "$health"
mkdir "$health"
for turn in first second; do
  new_run "teardown-health-stays-$turn" host-applied
  boot - teardown --host-only
  check "teardown while health.json alone cannot be removed, the $turn time: exit 3, and it says what to do" \
    [ "$rc" -eq 3 -a "$(grep -c '^REFUSED: .* could not be removed\. .*Run the same command again$' "$out")" = 1 -a "$(grep -c 'nothing to do' "$out")" = 0 -a ! -e "$root/etc/relay-agent-host/release.pub" ]
done
rmdir "$health"
: >"$health"
new_run teardown-health-goes host-applied
boot - teardown --host-only
check "teardown when health.json is what is left and can be removed: exit 0, and it is gone" [ "$rc" -eq 0 -a ! -e "$health" ]
put_back

new_run teardown host-applied
: >"$run/pull-runs"
: >"$run/pull-begins-late"
boot - teardown
check "teardown: exit 0" rc_is 0
check "teardown: it waited for the pull that was going on, and for the one that began before the timer stopped" \
  [ ! -e "$run/pull-runs" -a ! -e "$run/pull-ends" -a ! -e "$run/pull-begins-late" ]
check "teardown: what the pull said is gone, though a run wrote it again" [ "$(ls "$metrics")" = apt.prom ]
"$PY" - "$sample/plan.json" >"$run/expected" <<'PYEOF'
import json, sys
plan = json.load(open(sys.argv[1], encoding="utf-8"))
tokens = {t["user"]: t for t in plan["tokens"]}
for user in reversed([u["id"] for u in plan["users"]]):
    token = tokens[user]
    rows = sorted((r["path"], r["role"]) for r in plan["acls"] if r["token"] == token["name"])
    for path, role in rows:
        print(f"pveum acl delete {path} --tokens {user}!{token['token_id']} --roles {role}")
    print(f"pveum user token remove {user} {token['token_id']}")
    for path, role in rows:
        print(f"pveum acl delete {path} --users {user} --roles {role}")
    print(f"pveum user delete {user}")
for role in reversed(plan["roles"]):
    print(f"pveum role delete {role['id']}")
for pool in reversed(plan["pools"]):
    print(f"pveum pool delete {pool['id']}")
store = plan["store"]
print("systemctl reload-or-restart relay-agent-store.service")
print(f"pvesm remove {store['image_id']}\npvesm remove {store['vm_disk_id']}")
print("systemctl disable --now relay-agent-store.service")
print(f"lvremove --yes {store['source_vg']}/relay-agent-store")
print("systemctl daemon-reload")
print("pvesh set /cluster/options --next-id lower=100,upper=999999")
print("systemctl disable --now relay-agent-host-pull.timer")
print("systemctl daemon-reload")
PYEOF
tr -d '\r' <"$run/expected" >"$run/expected.lf"
mutating >"$run/actual"
if diff -u "$run/expected.lf" "$run/actual" >"$run/diff"; then
  pass "teardown: the exact ordered command list, the reverse of identity ($(wc -l <"$run/actual" | tr -d ' ') commands)"
else
  fail "teardown: the exact ordered command list"
  sed 's/^/     /' "$run/diff" | head -40
fi
check "teardown: the pinned key, the source and the units are gone" [ ! -e "$root/etc/relay-agent-host/release.pub" -a ! -e "$root/etc/relay-agent-host/source.json" -a ! -e "$root/etc/systemd/system/relay-agent-host-pull.timer" -a ! -e "$root/etc/systemd/system/relay-agent-host-pull.service" ]
check "teardown: the store's unit and script are gone" [ ! -e "$root/usr/local/sbin/relay-agent-store" -a ! -e "$root/etc/systemd/system/relay-agent-store.service" ]
check "teardown: the next-id record is used up" [ ! -e "$root/var/lib/relay-agent-bootstrap/next-id.saved.json" ]
mkdir "$home/next-id.saved.json"
new_run teardown-record-stays host-fresh
boot - teardown
check "teardown while the next-id record cannot be removed: exit 3, and it says what to do" [ "$rc" -eq 3 -a "$(grep -c '^REFUSED: the next-id range .* could not be removed\. Run the same command again$' "$out")" = 1 ]
rmdir "$home/next-id.saved.json"

new_run teardown-again host-fresh
boot - teardown
check "teardown again: exit 0, nothing to do" [ "$rc" -eq 0 -a -z "$(mutating)" ]

# ---- 8. across every run ---------------------------------------------------------------------------------------------
check "no run ever called qm or pct" never_tripped
check "nothing but \`host\` ever asked the edge" edge_only_from_host
check "no run left a file in the temp directory" tmp_is_clean
check "no recorded environment ever held a canary" bash -c "! grep -q -F -e '$PVE_CANARY' -e '$BAO_CANARY' -e '$KEY_CANARY' -e '$CLUSTER_CANARY' -e '$FORGE_CANARY' '$work'/run.*/env"
check "no recorded argv ever held a canary" bash -c "! grep -q -F -e '$PVE_CANARY' -e '$BAO_CANARY' -e '$KEY_CANARY' -e '$CLUSTER_CANARY' -e '$FORGE_CANARY' '$work'/run.*/calls"
check "nothing the script printed ever held a canary" bash -c "! grep -q -F -e '$PVE_CANARY' -e '$BAO_CANARY' -e '$KEY_CANARY' -e '$CLUSTER_CANARY' -e '$FORGE_CANARY' '$work'/run.*/out"

new_run traced host-fresh
with_bao
env TMPDIR="$work/tmp" RELAY_AGENT_BOOTSTRAP_TEST_ROOT="$root" bash -x "$script" \
  --identity "$sample/identity.yaml" --vnets "$sample/vnets.yaml" --site "$sample/site.yaml" --dry-run identity >"$out" 2>&1 </dev/null
rc=$?
# A dry run prints no "+ command" line of its own, so any line starting with "+" is a trace line.
check "run under bash -x: tracing is switched off at the first line" [ "$rc" -eq 0 -a "$(grep -c '^+' "$out")" -le 1 ]
check "run under bash -x: the one trace line is the switch itself" [ "$(grep '^+' "$out")" = "+ set +x" ]

echo
if [ "$fails" -ne 0 ]; then
  echo "$fails of $checks checks FAILED"
  exit 1
fi
echo "all $checks checks passed"
