#!/bin/sh
# READ ONLY. What this Proxmox host is configured to fetch through the edge (the VIP, or a name in an edge zone).
# Stage S20d of the relay VM-per-agent provider plan; docs/runbooks/relay-agent-vm-edge-tier.md, step 1.
#
# Run it ON a Proxmox host, from a checkout on the operator's machine. It is not installed anywhere:
#
#     ssh root@192.168.0.2 sh -s -- 192.168.0.51 relay.chifor.me git.chifor.me < scripts/edge/pve-edge-inventory.sh
#
#   $1      the edge VIP (default 192.168.0.51, the registry's `vip`)
#   $2...   names to resolve on this host (optional): what `getent` answers for each, as this host's resolver sees it
#
# It changes nothing, opens no connection (the one exception is the resolver lookup for the names you pass), and
# reads no credential:
#   * from a matching file it prints the FILE NAME and the host names found in it, never the line: a webhook URL
#     or a remote can carry a token in its path, query or userinfo;
#   * /etc/pve/priv is never read; guest configurations are counted, not listed (a guest's own configuration is
#     not a fetch made by the host).
# Exit status is always 0: a missing file or tool is reported in the output, where the reader sees it.
set -u

VIP=${1:-192.168.0.51}
[ "$#" -gt 0 ] && shift
# The edge zones (kubernetes/edge/hostnames.yaml `zones`); scripts/tests/test_edge_render.py keeps this in step.
ZONES='chifor\.me|specpulse\.ai'
NAME_RE="[A-Za-z0-9_.-]*($ZONES)"
VIP_RE=$(printf '%s' "$VIP" | sed 's/\./\\./g')
MATCH="$NAME_RE|$VIP_RE([^0-9]|\$)"

say() { printf '\n## %s\n' "$1"; }
have() { command -v "$1" >/dev/null 2>&1; }

echo "# edge fetch inventory of $(hostname) at $(date -u +%Y-%m-%dT%H:%M:%SZ), VIP $VIP (read only)"

say "host"
if have pveversion; then pveversion | head -n 1; else echo "pveversion: not found (is this a Proxmox host?)"; fi
ip -4 -o addr show scope global 2>/dev/null | awk '{print $2, $4}' || echo "ip: not available"

say "resolver"
grep -E '^(nameserver|search|domain)' /etc/resolv.conf 2>/dev/null || echo "/etc/resolv.conf: unreadable"

say "/etc/hosts entries for the VIP or an edge zone"
grep -nE "$MATCH" /etc/hosts 2>/dev/null || echo "none"

say "what this host resolves the given names to (the VIP means: this host reaches that name through the edge)"
if [ "$#" -eq 0 ]; then
  echo "no names given"
else
  for name in "$@"; do
    printf '%s -> %s\n' "$name" "$(getent ahostsv4 "$name" 2>/dev/null | awk 'NR==1 {print $1}')"
  done
fi

say "files that name an edge host or the VIP (file: names found; the lines are not printed)"
found=0
for root in /etc/pve /etc/apt /etc/systemd/system /etc/cron.d /etc/cron.hourly /etc/cron.daily /etc/cron.weekly \
  /etc/cron.monthly /etc/crontab /var/spool/cron/crontabs /etc/default /etc/environment /etc/network \
  /etc/postfix /etc/alloy /etc/prometheus /etc/docker /etc/containers /etc/gitconfig /root/.gitconfig \
  /root/.config/git /usr/local/sbin /usr/local/bin /opt; do
  [ -e "$root" ] || continue
  grep -rIlE --exclude-dir=priv --exclude-dir=qemu-server --exclude-dir=lxc "$MATCH" "$root" 2>/dev/null
done | sort -u | while IFS= read -r file; do
  names=$(grep -ohE "$NAME_RE|$VIP_RE" "$file" 2>/dev/null | sort -u | tr '\n' ' ')
  printf '%s: %s\n' "$file" "$names"
  found=1
done
# the loop above runs in a subshell, so say "none" from a second, cheap test
for root in /etc/pve /etc/apt /etc/systemd/system /etc/cron.d /etc/crontab /var/spool/cron/crontabs /etc/default \
  /etc/environment /usr/local/sbin /usr/local/bin /root/.gitconfig; do
  [ -e "$root" ] || continue
  if grep -rIqE --exclude-dir=priv --exclude-dir=qemu-server --exclude-dir=lxc "$MATCH" "$root" 2>/dev/null; then
    found=1
    break
  fi
done
[ "$found" = 1 ] || echo "none in the main locations (see the list of roots in this script)"

say "guest configurations that name an edge host (counted only: not a fetch by the host)"
guests=$(grep -rIlE "$MATCH" /etc/pve/nodes/*/qemu-server /etc/pve/nodes/*/lxc 2>/dev/null | wc -l)
echo "$guests file(s)"

say "Proxmox notification targets and matchers (type and name; server or URL host only)"
if [ -r /etc/pve/notifications.cfg ]; then
  awk '
    /^[a-z-]+:[ \t]/ { print; next }
    $1 == "server" { print "  server " $2 }
    $1 == "url" { u = $2; sub(/^[a-z]+:\/\//, "", u); sub(/[\/?#].*$/, "", u); sub(/^.*@/, "", u); print "  url-host " u }
    $1 == "target" || $1 == "mailto" || $1 == "mailto-user" || $1 == "disable" { print "  " $1 " " $2 }
  ' /etc/pve/notifications.cfg
else
  echo "/etc/pve/notifications.cfg: not present (only the built-in mail-to-root target)"
fi

say "ACME (accounts by name; each node's acme and acmedomain lines)"
if have pvenode; then pvenode acme account list 2>/dev/null || echo "no ACME account"; else echo "pvenode: not found"; fi
grep -HE '^acme' /etc/pve/nodes/*/config 2>/dev/null || echo "no node has an acme line"

say "storage servers (type and id; server, portal and datastore only)"
if [ -r /etc/pve/storage.cfg ]; then
  awk '
    /^[a-z]+:[ \t]/ { print; next }
    $1 == "server" || $1 == "portal" || $1 == "datastore" || $1 == "export" { print "  " $1 " " $2 }
  ' /etc/pve/storage.cfg
else
  echo "/etc/pve/storage.cfg: unreadable"
fi

say "apt sources (hosts)"
grep -rhoE 'https?://[^/ ]+' /etc/apt/sources.list /etc/apt/sources.list.d 2>/dev/null \
  | sed 's#://[^@/]*@#://#' | sort -u || true

say "URL hosts in local units, timers, cron and local scripts (count, host; userinfo removed)"
grep -rIhoE "https?://[^/ \"'<>\$]+" /etc/systemd/system /etc/cron.d /etc/crontab /var/spool/cron/crontabs \
  /usr/local/sbin /usr/local/bin 2>/dev/null | sed 's#://[^@/]*@#://#' | sort | uniq -c | sort -rn || true

say "timers (so a fetch that runs rarely is not missed)"
if have systemctl; then
  systemctl list-timers --all --no-pager --no-legend 2>/dev/null | awk '{print $(NF-1), $NF}' | sort -u
else
  echo "systemctl: not found"
fi

say "connections to the VIP right now"
if have ss; then
  ss -Htn dst "$VIP" 2>/dev/null | awk '{print $1, $4, $5}'
  echo "$(ss -Htn dst "$VIP" 2>/dev/null | wc -l) socket(s)"
else
  echo "ss: not found"
fi
if have conntrack; then
  echo "$(conntrack -L -d "$VIP" 2>/dev/null | wc -l) conntrack entr(ies) to the VIP (includes forwarded guests)"
else
  echo "conntrack: not installed (not needed; the edge access log is the record, see the runbook)"
fi

echo
echo "# end of inventory"
exit 0
