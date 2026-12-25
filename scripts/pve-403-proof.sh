#!/usr/bin/env bash
# pve-403-proof.sh - prove what the Relay agent-VM Proxmox token is REFUSED.
#
# Run by the operator, from the host arranged for the live stages, with the TEST token.
# Runbook: docs/runbooks/relay-agent-vm-proxmox-identity.md, "The 403 proof".
#
#   scripts/pve-403-proof.sh --list            # print the probes; reads no token, sends nothing
#   scripts/pve-403-proof.sh > s19-403.md      # run them; a markdown report on stdout
#
# Every probe expects HTTP 403 exactly. 401 is not a pass (a dead token is refused everything).
# Three control reads must answer 200 first, so that a token that can do nothing cannot pass.
#
# A probe that is NOT refused must still change nothing. Each one is built for that:
#   - a configuration write carries a digest of forty zeros, which a permitted call then rejects;
#   - a create or clone names a VMID that already exists;
#   - the template delete is sent only after the template is read back with protection=1;
#   - the two firewall writes land, if permitted, on the scratch test VM only.
# Whether Proxmox checks the permission before those guards is itself unproved; a row that is not
# 403 is a finding to read, never a row to "fix" by loosening the probe.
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
#   SCRATCH_VMID       a STOPPED scratch VM in the test pool, created by the operator as root
#   TEMPLATE_VMID      the agent template (outside the pool, protection=1)
#   FOREIGN_VMID       any VM outside the pool, on NODE; it is read and never changed
#   STORAGE            the dedicated agent storage id
#   FOREIGN_STORAGES   storages the token must not allocate on ("local-lvm qnap-nfs")
#   FOREIGN_VOLUME     a volume id of another guest, e.g. "<storage>:vm-<FOREIGN_VMID>-disk-0"
#   AGENT_BRIDGE       the agent bridge (O1)
#   LAN_BRIDGE         the flat-LAN bridge (vmbr0)
#   NETWORK_OWNER      "template" (O13 default) or "backend"; "backend" skips the NIC probes
set -euo pipefail

ZERO_DIGEST="0000000000000000000000000000000000000000"
PROBE_MAC="02:00:00:00:04:03" # locally administered; only ever sent in a call expected to be refused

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
  : "${AGENT_BRIDGE:=<AGENT_BRIDGE>}" "${LAN_BRIDGE:=<LAN_BRIDGE>}" "${NETWORK_OWNER:=template}"
else
  need PVE_ORIGIN PVE_CA_FILE PVE_TOKEN_FILE NODE OTHER_NODES POOL SCRATCH_VMID TEMPLATE_VMID \
    FOREIGN_VMID STORAGE FOREIGN_STORAGES FOREIGN_VOLUME AGENT_BRIDGE LAN_BRIDGE NETWORK_OWNER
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

# ---- the probes: "label|METHOD|path|form data (&-joined, already URL-safe)" ----
PROBES=()
add() { PROBES+=("$1|$2|$3|${4:-}"); }

vm="/nodes/$NODE/qemu/$SCRATCH_VMID"
tpl="/nodes/$NODE/qemu/$TEMPLATE_VMID"
foreign="/nodes/$NODE/qemu/$FOREIGN_VMID"

add "VM outside the pool: read config" GET "$foreign/config"
add "VM outside the pool: read status" GET "$foreign/status/current"
add "VM outside the pool: write config" POST "$foreign/config" "description=pve-403-proof&digest=$ZERO_DIGEST"
add "Console: VNC proxy" POST "$vm/vncproxy"
add "Console: terminal proxy" POST "$vm/termproxy"
add "Guest agent: exec" POST "$vm/agent/exec" "command=/bin/true"
add "Cluster firewall: read groups" GET "/cluster/firewall/groups"
add "Cluster firewall: read IP sets" GET "/cluster/firewall/ipset"
add "Cluster firewall: read rules" GET "/cluster/firewall/rules"
add "Cluster firewall: write options" PUT "/cluster/firewall/options" "enable=0&digest=$ZERO_DIGEST"
for other in $OTHER_NODES; do
  add "Create on $other (existing VMID)" POST "/nodes/$other/qemu" "vmid=$SCRATCH_VMID&pool=$POOL"
  add "Clone on $other (existing VMID)" POST "/nodes/$other/qemu/$TEMPLATE_VMID/clone" "newid=$SCRATCH_VMID&pool=$POOL&description=pve-403-proof"
done
for other_storage in $FOREIGN_STORAGES; do
  add "Allocate on $other_storage" POST "$vm/config" "scsi1=$other_storage:1&digest=$ZERO_DIGEST"
done
add "Attach a foreign disk" POST "$vm/config" "scsi1=$FOREIGN_VOLUME&digest=$ZERO_DIGEST"
add "move_disk to a VM outside the pool" POST "$vm/move_disk" "disk=scsi0&target-vmid=$FOREIGN_VMID&target-disk=unused9&digest=$ZERO_DIGEST&target-digest=$ZERO_DIGEST"
add "Template: write config" POST "$tpl/config" "description=pve-403-proof&digest=$ZERO_DIGEST"
add "Template: convert to template" POST "$tpl/template"
add "Template: delete" DELETE "$tpl?purge=0&destroy-unreferenced-disks=0"
if [ "$NETWORK_OWNER" = "template" ]; then
  add "NIC: move net0 to $LAN_BRIDGE" POST "$vm/config" "net0=virtio,bridge=$LAN_BRIDGE,firewall=1&digest=$ZERO_DIGEST"
  add "NIC: clear the tag" POST "$vm/config" "net0=virtio,bridge=$AGENT_BRIDGE,firewall=1&digest=$ZERO_DIGEST"
  add "NIC: firewall=0" POST "$vm/config" "net0=virtio,bridge=$AGENT_BRIDGE,firewall=0&digest=$ZERO_DIGEST"
  add "NIC: change the MAC" POST "$vm/config" "net0=virtio=$PROBE_MAC,bridge=$AGENT_BRIDGE,firewall=1&digest=$ZERO_DIGEST"
  add "VM firewall: switch off" PUT "$vm/firewall/options" "enable=0&digest=$ZERO_DIGEST"
  add "VM firewall: create an IP set" POST "$vm/firewall/ipset" "name=pve403proof&digest=$ZERO_DIGEST"
fi

if [ "$LIST_ONLY" -eq 1 ]; then
  echo "Controls (each must be 200): GET /version; GET $vm/config; GET $tpl/config"
  echo "Probes (each must be 403):"
  for probe in "${PROBES[@]}"; do
    IFS='|' read -r label method path data <<<"$probe"
    printf '  %-40s %-6s %s%s\n' "$label" "$method" "$path" "${data:+  [$data]}"
  done
  echo "${#PROBES[@]} probes"
  exit 0
fi

command -v curl >/dev/null || {
  echo "pve-403-proof: curl is required" >&2
  exit 2
}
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
status() {
  local method="$1" path="$2" data="${3:-}"
  local args=(--silent --show-error --output /dev/null --write-out '%{http_code}'
    --proto '=https' --max-redirs 0 --max-time 30 --cacert "$PVE_CA_FILE"
    --header "@$HEADER_FILE" --request "$method")
  if [ -n "$data" ]; then
    args+=(--data "$data")
  fi
  curl "${args[@]}" "$PVE_ORIGIN/api2/json$path" 2>/dev/null || true
}

# The one body this script reads: the template's own configuration, for the protection flag.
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
