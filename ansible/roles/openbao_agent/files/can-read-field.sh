#!/bin/bash
# can-read-field.sh <path> <field>: does the vault give this host the value of one field of one KV v2 document?
# Exit 0: yes. Any other exit: no, with one line that names the step. Values and the server's answers are never printed.
# It logs in with the host's own AppRole, so it also answers while the agent is down. BAO_ADDR names the vault.
set -uo pipefail
export BAO_CACERT=/usr/local/share/ca-certificates/ailab-root-ca.crt BAO_CLIENT_TIMEOUT=15
no() { echo "can-read-field: $*" >&2; exit 1; }

# On stdin, so neither value is an argument of a process.
BAO_TOKEN=$(printf '{"role_id":"%s","secret_id":"%s"}' "$(cat /etc/openbao-agent/role-id)" "$(cat /etc/openbao-agent/secret-id)" |
  /usr/local/bin/bao write -field=token auth/approle/login - 2>/dev/null) || no "the login failed"
export BAO_TOKEN
trap '/usr/local/bin/bao token revoke -self >/dev/null 2>&1' EXIT

/usr/local/bin/bao read -format=json "$1" 2>/dev/null | python3 -c '
import json, sys
value = json.load(sys.stdin)["data"]["data"][sys.argv[1]]
sys.exit(not (isinstance(value, str) and value.strip()))
' "$2" 2>/dev/null || no "$1 has no readable field $2"
