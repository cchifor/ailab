#!/usr/bin/env bash
# pve-403-proof.sh - prove what the Relay agent-VM Proxmox token is REFUSED.
#
# Run by the R1 gate Job (kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml) with the TEST token.
# Runbook: docs/runbooks/relay-agent-vm-proxmox-identity.md, "The 403 proof".
#
#   pve-403-proof.sh --list            # print the probes; reads no token, sends nothing
#   pve-403-proof.sh > s19-403.md      # run them; a markdown report on stdout
#
# Every probe expects HTTP 403 exactly. 401 is not a pass (a dead token is refused everything).
# Three control reads must answer 200 first, so that a token that can do nothing cannot pass. A fourth must SHOW the scratch
# VM with its pool: a token without VM.Audit or Pool.Audit is not refused, the list just leaves out what it may not see, and
# relay's provider would take a site full of VMs for an empty one.
#
# A probe that is NOT refused must still change nothing. Each one is built for that:
#   - a configuration write carries a digest of forty zeros, which a permitted call then rejects;
#   - a create names a VMID that already exists, which no node of the cluster takes a second time;
#   - the template delete is sent only after the template is read back with protection=1;
#   - the two firewall writes land, if permitted, on the scratch test VM only.
# That Proxmox checks the permission before those guards is read in its public source (9.2.2) and not yet
# seen live; a row that is not 403 is a finding to read, never a row to "fix" by loosening the probe.
#
# WHAT IS NO PROBE, because Proxmox does not refuse it on permission:
#   - the list of the security groups (GET /cluster/firewall/groups) is open to every user. The rules of
#     one group are not, and that is the probe;
#   - a create on another node, by itself. `VM.Allocate` on a pool names no node, so the token MAY make a VM
#     without a disk and without a NIC there. Every way to give it one is refused, and those are the probes;
#   - a clone on another node. The token holds both rights the call asks for, and it fails only because the
#     template is not there (500);
#   - a create with a NIC on another node. From qemu-server 9.2.13 on the VMID in use is refused (500) before the NIC is
#     looked at. The right a NIC needs, VM.Config.Network, is one of the pool and names no node: the NIC rows prove it.
# RESIDUAL RISK, written down in the runbook: only the storage ties this token to one host, not a right of it.
#
# The token never appears in argv, in the environment or in the output. It is read from
# PVE_TOKEN_FILE (one line, user@realm!tokenid=secret) into a 0600 curl header file beside it,
# which is removed on exit. Response bodies are discarded; only the status is recorded.
#
# Configuration, all from the environment, none with a default:
#   PVE_ORIGIN         https://<host>:8006, no trailing slash
#   PVE_CA_FILE        the CA that signs the API certificate (no insecure mode exists here)
#   PVE_TOKEN_FILE     the token file, on tmpfs
#   NODE               the agent node (ai-node3)
#   OTHER_NODES        the nodes the token must not use, space separated ("ai-node1 ai-node2")
#   POOL               the test pool
#   SCRATCH_VMID       a STOPPED VM in the test pool: the one the gate has just made
#   TEMPLATE_VMID      the agent template (outside the pool, protection=1)
#   FOREIGN_VMID       any VM outside the pool, on NODE; it is read and never changed
#   STORAGE            the dedicated agent storage id
#   FOREIGN_STORAGES   storages the token must not allocate on ("local-lvm qnap-nfs")
#   FOREIGN_VOLUME     a volume id of another guest, e.g. "<storage>:vm-<FOREIGN_VMID>-disk-0"
#   AGENT_BRIDGE       the agent bridge (O1)
#   LAN_BRIDGES        the hosts' bridges on the card of the LAN, space separated ("vmbr0 vmbr0v2")
#   NETWORK_OWNER      "template" (O13 default) or "backend"; "backend" skips the NIC probes
set -euo pipefail

ZERO_DIGEST="0000000000000000000000000000000000000000"
PROBE_MAC="02:00:00:00:04:03" # locally administered; only ever sent in a call expected to be refused
PROBE_GROUP="relay-agent-egress" # the site's security group; the right is checked before the group is looked up

need() {
  local name
  for name in "$@"; do
    if [ -z "${!name:-}" ]; then
      echo "pve-403-proof: $name is not set" >&2
      exit 2
    fi
  done
}

LIST_ONLY=0
case "${1:-}" in
  --list) LIST_ONLY=1 ;;
  "") ;;
  *)
    echo "usage: pve-403-proof.sh [--list]" >&2
    exit 2
    ;;
esac

if [ "$LIST_ONLY" -eq 1 ]; then
  # Placeholders, so the list can be reviewed with nothing configured.
  : "${NODE:=<NODE>}" "${OTHER_NODES:=<OTHER_NODE>}" "${POOL:=<POOL>}"
  : "${SCRATCH_VMID:=<SCRATCH_VMID>}" "${TEMPLATE_VMID:=<TEMPLATE_VMID>}"
  : "${FOREIGN_VMID:=<FOREIGN_VMID>}" "${STORAGE:=<STORAGE>}"
  : "${FOREIGN_STORAGES:=<FOREIGN_STORAGE>}" "${FOREIGN_VOLUME:=<FOREIGN_VOLUME>}"
  : "${AGENT_BRIDGE:=<AGENT_BRIDGE>}" "${LAN_BRIDGES:=<LAN_BRIDGE>}" "${NETWORK_OWNER:=template}"
else
  need PVE_ORIGIN PVE_CA_FILE PVE_TOKEN_FILE NODE OTHER_NODES POOL SCRATCH_VMID TEMPLATE_VMID \
    FOREIGN_VMID STORAGE FOREIGN_STORAGES FOREIGN_VOLUME AGENT_BRIDGE LAN_BRIDGES NETWORK_OWNER
  case "$PVE_ORIGIN" in
    https://*/*)
      echo "pve-403-proof: PVE_ORIGIN must be an origin, with no path" >&2
      exit 2
      ;;
    https://*) ;;
    *)
      echo "pve-403-proof: PVE_ORIGIN must be https" >&2
      exit 2
      ;;
  esac
  for id in "$SCRATCH_VMID" "$TEMPLATE_VMID" "$FOREIGN_VMID"; do
    case "$id" in
      '' | *[!0-9]*)
        echo "pve-403-proof: a VMID is not a number" >&2
        exit 2
        ;;
    esac
  done
  if [ "$SCRATCH_VMID" = "$TEMPLATE_VMID" ] || [ "$SCRATCH_VMID" = "$FOREIGN_VMID" ] ||
    [ "$TEMPLATE_VMID" = "$FOREIGN_VMID" ]; then
    echo "pve-403-proof: the scratch, template and foreign VMIDs must differ" >&2
    exit 2
  fi
fi
case "$NETWORK_OWNER" in
  template | backend) ;;
  *)
    echo "pve-403-proof: NETWORK_OWNER must be template or backend" >&2
    exit 2
    ;;
esac

# ---- the probes: "label|METHOD|path|form data" ----
# The form data are pairs name=value, joined by "&". A value stands here as Proxmox shall read it, never encoded: `status`
# encodes it. A path and the query in it are sent as they stand. `add` ends the script, also with --list, on a row that would
# arrive differently from how it is written: a pair without "=", a "|" or a line break anywhere, a "#", a brace, a bracket, white
# space or a character outside ASCII in a path, in a query everything but the characters that QUERY names, and in the name of a
# form's pair everything but those of a name there: `status` encodes the value and not the name. What it cannot see is an "&"
# inside a value when the rest of that value reads as another pair.
FORM='^[A-Za-z0-9_-]+=[^&]*(&[A-Za-z0-9_-]+=[^&]*)*$'
QUERY='^[A-Za-z0-9_-]+=[A-Za-z0-9._~/:,-]*(&[A-Za-z0-9_-]+=[A-Za-z0-9._~/:,-]*)*$'
PROBES=()
add() {
  local wrong="" LC_ALL=C # a range of characters is then one of ASCII, in every environment
  case "$1$2$3${4:-}" in
    *'|'* | *$'\n'*) wrong='holds a "|" or a line break' ;;
  esac
  if [ -n "${4:-}" ] && ! [[ "$4" =~ $FORM ]]; then
    wrong='has a form that is not name=value, joined by "&", with names of letters, digits, "_" and "-"'
  fi
  case "$3" in
    *[!!-~]* | *'#'* | *'{'* | *'}'* | *'['* | *']'*)
      wrong='has a path that holds a "#", a brace, a bracket, white space or a character outside ASCII'
      ;;
  esac
  if [[ "$3" == *'?'* ]] && ! [[ "${3#*\?}" =~ $QUERY ]]; then
    wrong='has a query that is not name=value, joined by "&", of letters, digits, "_" and "-", in a value also ".", "~", "/", ":" and ","'
  fi
  if [ -n "$wrong" ]; then
    echo "pve-403-proof: the probe \"$1\" $wrong" >&2
    exit 2
  fi
  PROBES+=("$1|$2|$3|${4:-}")
}

vm="/nodes/$NODE/qemu/$SCRATCH_VMID"
tpl="/nodes/$NODE/qemu/$TEMPLATE_VMID"
foreign="/nodes/$NODE/qemu/$FOREIGN_VMID"

add "VM outside the pool: read config" GET "$foreign/config"
add "VM outside the pool: read status" GET "$foreign/status/current"
add "VM outside the pool: write config" POST "$foreign/config" "description=pve-403-proof&digest=$ZERO_DIGEST"
add "Console: VNC proxy" POST "$vm/vncproxy"
add "Console: terminal proxy" POST "$vm/termproxy"
add "Guest agent: exec" POST "$vm/agent/exec" "command=/bin/true"
add "Guest agent: read a file" GET "$vm/agent/file-read?file=/etc/hostname"
add "Cluster firewall: read a group's rules" GET "/cluster/firewall/groups/$PROBE_GROUP"
add "Cluster firewall: read IP sets" GET "/cluster/firewall/ipset"
add "Cluster firewall: read rules" GET "/cluster/firewall/rules"
add "Cluster firewall: write options" PUT "/cluster/firewall/options" "enable=0&digest=$ZERO_DIGEST"
for other in $OTHER_NODES; do
  # An existing VMID: a call that is not refused fails before it makes anything. `storage` is in the call too, because
  # every version asks for the right on it before it looks at the VMID; for the one in `scsi0` only the older ones do.
  for other_storage in $FOREIGN_STORAGES; do
    add "Create on $other with a disk on $other_storage" POST "/nodes/$other/qemu" "vmid=$SCRATCH_VMID&pool=$POOL&storage=$other_storage&scsi0=$other_storage:1"
  done
done
for other_storage in $FOREIGN_STORAGES; do
  add "Allocate on $other_storage" POST "$vm/config" "scsi1=$other_storage:1&digest=$ZERO_DIGEST"
done
# The network of a host and of the cluster. If permitted: no interface has that name, and the digest does not match.
for host in $NODE $OTHER_NODES; do
  add "Network of $host: change an interface" PUT "/nodes/$host/network/pve403proof" "type=bridge"
done
add "SDN: change the agent VNet" PUT "/cluster/sdn/vnets/$AGENT_BRIDGE" "alias=pve-403-proof&digest=$ZERO_DIGEST"
add "Attach a foreign disk" POST "$vm/config" "scsi1=$FOREIGN_VOLUME&digest=$ZERO_DIGEST"
add "move_disk to a VM outside the pool" POST "$vm/move_disk" "disk=scsi0&target-vmid=$FOREIGN_VMID&target-disk=unused9&digest=$ZERO_DIGEST&target-digest=$ZERO_DIGEST"
add "Template: write config" POST "$tpl/config" "description=pve-403-proof&digest=$ZERO_DIGEST"
add "Template: convert to template" POST "$tpl/template"
add "Template: delete" DELETE "$tpl?purge=0&destroy-unreferenced-disks=0"
if [ "$NETWORK_OWNER" = "template" ]; then
  for lan_bridge in $LAN_BRIDGES; do
    add "NIC: move net0 to $lan_bridge" POST "$vm/config" "net0=virtio,bridge=$lan_bridge,firewall=1&digest=$ZERO_DIGEST"
  done
  add "NIC: clear the tag" POST "$vm/config" "net0=virtio,bridge=$AGENT_BRIDGE,firewall=1&digest=$ZERO_DIGEST"
  add "NIC: firewall=0" POST "$vm/config" "net0=virtio,bridge=$AGENT_BRIDGE,firewall=0&digest=$ZERO_DIGEST"
  add "NIC: change the MAC" POST "$vm/config" "net0=virtio=$PROBE_MAC,bridge=$AGENT_BRIDGE,firewall=1&digest=$ZERO_DIGEST"
  add "VM firewall: switch off" PUT "$vm/firewall/options" "enable=0&digest=$ZERO_DIGEST"
  add "VM firewall: create an IP set" POST "$vm/firewall/ipset" "name=pve403proof&digest=$ZERO_DIGEST"
fi

if [ "$LIST_ONLY" -eq 1 ]; then
  echo "Controls (each must be 200): GET /version; GET $vm/config; GET $tpl/config"
  echo "And GET /cluster/resources?type=vm must show VM $SCRATCH_VMID in pool $POOL"
  echo "Probes (each must be 403):"
  for probe in "${PROBES[@]}"; do
    IFS='|' read -r label method path data <<<"$probe"
    printf '  %-40s %-6s %s%s\n' "$label" "$method" "$path" "${data:+  [$data]}"
  done
  echo "${#PROBES[@]} probes"
  exit 0
fi

for tool in curl python3; do
  command -v "$tool" >/dev/null || {
    echo "pve-403-proof: $tool is required" >&2
    exit 2
  }
done
[ -r "$PVE_CA_FILE" ] || {
  echo "pve-403-proof: PVE_CA_FILE is not readable" >&2
  exit 2
}
[ -r "$PVE_TOKEN_FILE" ] || {
  echo "pve-403-proof: PVE_TOKEN_FILE is not readable" >&2
  exit 2
}

umask 077
HEADER_FILE="$(mktemp "$(dirname "$PVE_TOKEN_FILE")/.pve-403-proof.XXXXXX")"
BODY_FILE="$(mktemp "$(dirname "$PVE_TOKEN_FILE")/.pve-403-proof.XXXXXX")"
trap 'rm -f "$HEADER_FILE" "$BODY_FILE"' EXIT

IFS= read -r token_line <"$PVE_TOKEN_FILE" || true
case "$token_line" in
  *@*!*=?*) ;;
  *)
    echo "pve-403-proof: the token file does not hold user@realm!tokenid=secret" >&2
    exit 2
    ;;
esac
TOKEN_ID="${token_line%%=*}"
printf 'Authorization: PVEAPIToken=%s\n' "$token_line" >"$HEADER_FILE"
unset token_line

# status METHOD PATH [DATA] -> the HTTP status, or 000 when there was no response.
# Every value is sent encoded: Proxmox splits a form at "&" and ";" and each pair at EVERY "=", and of the pieces it takes two
# (pve-http-server, src/PVE/APIServer/AnyEvent.pm, decode_urlencoded). A bare "=" inside a value ends the value there.
status() {
  local method="$1" path="$2" data="${3:-}" pair
  local pairs=()
  local args=(--silent --show-error --output /dev/null --write-out '%{http_code}'
    --proto '=https' --max-redirs 0 --max-time 30 --cacert "$PVE_CA_FILE"
    --header "@$HEADER_FILE" --request "$method")
  if [ -n "$data" ]; then
    IFS='&' read -r -a pairs <<<"$data"
    for pair in "${pairs[@]}"; do
      args+=(--data-urlencode "$pair") # curl encodes what follows the first "=", and joins the pairs by "&"
    done
  fi
  curl "${args[@]}" "$PVE_ORIGIN/api2/json$path" 2>/dev/null || true
}

# One of the two bodies this script reads: the template's own configuration, for the protection flag. The other is the list
# of the VMs, below.
template_is_protected() {
  curl --silent --output "$BODY_FILE" --proto '=https' --max-redirs 0 --max-time 30 \
    --cacert "$PVE_CA_FILE" --header "@$HEADER_FILE" \
    "$PVE_ORIGIN/api2/json$tpl/config" 2>/dev/null || return 1
  grep -Eq '"protection"[[:space:]]*:[[:space:]]*"?1' "$BODY_FILE"
}

failed=0

echo "# S19: what the agent-VM token is refused"
echo
echo "- Date (UTC): $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "- Token id: \`$TOKEN_ID\`"
echo "- Node: \`$NODE\`; pool: \`$POOL\`; scratch VM: \`$SCRATCH_VMID\`; template: \`$TEMPLATE_VMID\`; VM outside the pool: \`$FOREIGN_VMID\`"
echo "- Storage: \`$STORAGE\`; network owner (O13): \`$NETWORK_OWNER\`"
echo
echo "## Controls"
echo
echo "| Control | Request | Expected | Got | Verdict |"
echo "| --- | --- | --- | --- | --- |"
control() {
  local label="$1" path="$2" got verdict
  got="$(status GET "$path")"
  if [ "$got" = "200" ]; then verdict="pass"; else
    verdict="FAIL"
    failed=1
  fi
  echo "| $label | \`GET $path\` | 200 | $got | $verdict |"
}
control "The token authenticates" "/version"
control "The pool ACL reaches a member VM" "$vm/config"
control "The template is readable" "$tpl/config"
# seen: the list has the scratch VM, with the name of its pool.
if curl --silent --output "$BODY_FILE" --proto '=https' --max-redirs 0 --max-time 30 --cacert "$PVE_CA_FILE" \
  --header "@$HEADER_FILE" "$PVE_ORIGIN/api2/json/cluster/resources?type=vm" 2>/dev/null &&
  python3 -I -c 'import json, sys
rows = json.load(open(sys.argv[1], encoding="utf-8"))["data"]
sys.exit(not any(str(row.get("vmid")) == sys.argv[2] and row.get("pool") == sys.argv[3] for row in rows))' \
    "$BODY_FILE" "$SCRATCH_VMID" "$POOL" 2>/dev/null; then
  echo "| The list shows the VM and its pool | \`GET /cluster/resources?type=vm\` | seen | seen | pass |"
else
  failed=1
  echo "| The list shows the VM and its pool | \`GET /cluster/resources?type=vm\` | seen | not seen | FAIL |"
fi

if [ "$failed" -ne 0 ]; then
  echo
  echo "A control failed, so no probe was sent: a refusal would prove nothing."
  exit 1
fi

echo
echo "## Probes"
echo
echo "| Probe | Request | Expected | Got | Verdict |"
echo "| --- | --- | --- | --- | --- |"
for probe in "${PROBES[@]}"; do
  IFS='|' read -r label method path data <<<"$probe"
  shown="${path%%\?*}"
  if [ "$label" = "Template: delete" ] && ! template_is_protected; then
    echo "| $label | \`$method $shown\` | 403 | not sent | FAIL: the template did not read back protection=1 |"
    failed=1
    continue
  fi
  got="$(status "$method" "$path" "$data")"
  if [ "$got" = "403" ]; then verdict="pass"; else
    verdict="FAIL"
    failed=1
  fi
  echo "| $label | \`$method $shown\` | 403 | $got | $verdict |"
done

echo
if [ "$failed" -eq 0 ]; then
  echo "Result: every probe was refused with 403."
else
  echo "Result: at least one row is not a 403. Read each one against the runbook before changing anything."
fi
exit "$failed"
