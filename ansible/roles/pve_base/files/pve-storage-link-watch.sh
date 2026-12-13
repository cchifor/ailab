#!/usr/bin/env bash
# pve-storage-link-watch - watch the host's Thunderbolt storage link to the QNAP for the TX wedge and publish
# what it sees for node_exporter's textfile collector. Deployed by the pve_base role (tag storage_link_watch) as
# /usr/local/sbin/pve-storage-link-watch on the hosts whose storage link is Thunderbolt (inventory storage_role
# tb: ai-node1/2); pve-storage-link-watch.timer runs it every 30 s.
#
# ALERT ONLY. It reads sysfs and sends one ping per run. It never changes the link: no `ip link`, no ifup/ifdown.
# Owner decision (ailab#2308): a bounce leaves read-only iSCSI remounts behind that need a manual sweep, so a
# person bounces the link and does the sweep. docs/runbooks/qnap-storage-setup.md "13. Thunderbolt TX wedge".
#
# THE WEDGE (2026-12-12, ai-node2): both ends reported the link up with carrier and the kernel logged nothing,
# but the host transmitted nothing: tx_packets stayed flat while rx_packets grew (the NAS still sent), ARP for
# the NAS stayed in PROBE, and every NFS and iSCSI request on the link hung (talos-cp2 NotReady ~11 min).
# A healthy link never has a flat tx window here: each run's own ping sends at least one packet (the echo, or an
# ARP request while the neighbour is unresolved) before the counters are read, and the CP disk writes keep it
# above ~150 pkt/s. So, per run, against the previous run's counters:
#   stuck  = the link is up (operstate up, carrier 1) AND the ping was sent but got no reply (exit 1) AND
#            tx_packets did not move
#   wedged = stuck for WEDGE_RUNS consecutive runs AND rx_packets moved during those runs
# Only ping's exit 1 counts. iputils ping exits 1 when it sent and no reply came; that is the wedge, where the
# packet is accepted by the kernel and never leaves (12-12: queued behind the unresolved neighbour). It exits 2 when
# it could not send at all (connect or sendto failed: no IPv4 address or route on the interface, as before
# tb-link.timer's ifup). A flat tx then says nothing about the driver, while the NAS's ARP broadcasts keep rx
# moving, so it would be a false wedge. timeout's 124 (a hung ping) and 126/127 (ping not runnable, or missing)
# cannot judge either, and unlike exit 2 they are the detector's own fault: probe_ok 0, below.
# A run without a usable previous sample (the first run of a boot, the interface re-created, a counter that went
# backwards, a read that failed) is never stuck, so it ends a streak.
#
# Writes <dir>/pve_storage_link.prom in one rename (a temp file in the same dir; node_exporter reads only *.prom).
# Labels {iface,peer} on the per-link series:
#   pve_storage_link_present{..}           1 when the interface exists in sysfs
#   pve_storage_link_up{..}                1 when operstate is up and carrier is 1
#   pve_storage_link_ping_ok{..}           1 when the one ping to the peer through the interface got its reply
#   pve_storage_link_tx_packets_delta{..}  tx_packets since the previous run  } only with a usable previous
#   pve_storage_link_rx_packets_delta{..}  rx_packets since the previous run  } sample (see above)
#   pve_storage_link_interval_seconds{..}  seconds since the previous run     }
#   pve_storage_link_tx_stuck_runs{..}     consecutive stuck runs, this one included (0 when not stuck)
#   pve_storage_link_wedged{..}            1 = the TX wedge signature (the critical alert reads it)
#   pve_storage_link_read_errors           sysfs reads that failed or did not parse in this run
#   pve_storage_link_state_write_ok        1 when this run's counters were saved for the next run
#   pve_storage_link_probe_ok              1 when this run's ping gave a verdict (exit 0, 1 or 2); 0 when it hung
#                                          (124) or could not run (126/127, or any other code)
#   pve_storage_link_watch_timestamp_seconds  when this file was written (the staleness alert reads it)
# read_errors > 0, state_write_ok 0 or probe_ok 0 means the detector cannot judge the link, and its wedged 0
# proves nothing:
# ProxmoxStorageLinkWatchUnhealthy warns, and the netdev fallback is not muted then.
# Every change of present, up, ping and wedged is said on stdout (the unit's journal), with a priority prefix
# under systemd: `journalctl -u pve-storage-link-watch`.
#
# The previous run is kept in <state dir>/state (tmpfs /run: a reboot starts from no sample, as it should). When
# it cannot be written, the old one is removed, so the next run starts over rather than comparing with it again.
#
# Environment: PVE_STORAGE_LINK_IFACE (default thunderbolt0), PVE_STORAGE_LINK_PEER (default 10.55.0.254),
# PVE_STORAGE_LINK_WEDGE_RUNS (default 3), PVE_STORAGE_LINK_PING_TIMEOUT_S (default 2),
# PVE_STORAGE_LINK_TEXTFILE_DIR (default /var/lib/prometheus/node-exporter), PVE_STORAGE_LINK_STATE_DIR (default
# /run/pve-storage-link-watch), test seams: PVE_STORAGE_LINK_SYSFS (default /sys/class/net), PVE_STORAGE_LINK_NOW
# (the timestamp to use).
set -u

IFACE="${PVE_STORAGE_LINK_IFACE:-thunderbolt0}"
PEER="${PVE_STORAGE_LINK_PEER:-10.55.0.254}"
WEDGE_RUNS="${PVE_STORAGE_LINK_WEDGE_RUNS:-3}"
PING_TIMEOUT_S="${PVE_STORAGE_LINK_PING_TIMEOUT_S:-2}"
DIR="${PVE_STORAGE_LINK_TEXTFILE_DIR:-/var/lib/prometheus/node-exporter}"
STATE_DIR="${PVE_STORAGE_LINK_STATE_DIR:-/run/pve-storage-link-watch}"
SYSFS="${PVE_STORAGE_LINK_SYSFS:-/sys/class/net}"
NOW="${PVE_STORAGE_LINK_NOW:-$(date +%s)}"
OUT="$DIR/pve_storage_link.prom"
STATE="$STATE_DIR/state"

# systemd reads a leading <N> on a service's output line as its syslog priority (SyslogLevelPrefix=yes).
log() { echo "${JOURNAL_STREAM:+<$1>}pve-storage-link-watch: $2"; } # $1 priority (3 err .. 6 info), $2 text

NUM='^(0|[1-9][0-9]*)$'
[[ "$IFACE" =~ ^[A-Za-z0-9_.-]{1,15}$ ]] || { log 3 "PVE_STORAGE_LINK_IFACE='$IFACE' is not an interface name"; exit 1; }
[[ "$PEER" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || { log 3 "PVE_STORAGE_LINK_PEER='$PEER' is not an IPv4 address"; exit 1; }
[[ "$WEDGE_RUNS" =~ ^[1-9][0-9]*$ ]] || { log 3 "PVE_STORAGE_LINK_WEDGE_RUNS='$WEDGE_RUNS' is not a count"; exit 1; }
[[ "$PING_TIMEOUT_S" =~ ^[1-9][0-9]*$ ]] || { log 3 "PVE_STORAGE_LINK_PING_TIMEOUT_S='$PING_TIMEOUT_S' is not seconds"; exit 1; }
[[ "$NOW" =~ $NUM ]] || { log 3 "the time '$NOW' is not a number"; exit 1; }

errors=0
VALUE=""
# Read one sysfs value into VALUE; count a failed read or a value that does not match $2 (as ec-fan-textfile).
read_value() { # $1 path, $2 regex
  VALUE=""
  { IFS= read -r VALUE < "$1"; } 2> /dev/null
  [[ "$VALUE" =~ $2 ]] && return 0
  errors=$((errors + 1))
  log 4 "cannot read $1 (got '$VALUE')"
  return 1
}

# ---- the previous run (key value lines; anything that does not parse is ignored) ----
declare -A PREV=()
had_state=0
if [ -f "$STATE" ]; then
  had_state=1
  while read -r k v; do
    [[ "$k" =~ ^[a-z_]+$ && "$v" =~ $NUM ]] && PREV[$k]=$v
  done < "$STATE"
fi

# ---- this run ----
present=0 up=0 ping_ok=0 ping_rc=-1 probe_ok=1 ifindex="" tx="" rx="" operstate="" carrier=0
dev="$SYSFS/$IFACE"
if [ -d "$dev" ]; then
  present=1
  read_value "$dev/operstate" '^[a-z]+$' && operstate=$VALUE
  # carrier refuses the read (EINVAL) while the interface is down: that is "no carrier", not an error.
  { IFS= read -r carrier < "$dev/carrier"; } 2> /dev/null
  [ "$carrier" = 1 ] || carrier=0
  [ "$operstate" = up ] && [ "$carrier" = 1 ] && up=1
  # The ping goes out BEFORE the counters are read, so a healthy link always moves tx_packets in this window.
  # -I binds it to the interface: the answer must come over this link, not a fallback route.
  timeout $((PING_TIMEOUT_S + 3)) ping -n -q -c 1 -W "$PING_TIMEOUT_S" -I "$IFACE" "$PEER" > /dev/null 2>&1
  ping_rc=$?
  [ "$ping_rc" -eq 0 ] && ping_ok=1
  # 0, 1 and 2 are ping's own verdicts (answered; sent, no reply; could not send). Anything else is timeout's 124
  # (ping hung past -W) or the shell's 126/127 (not runnable, missing): this run did not probe the link at all.
  case "$ping_rc" in 0 | 1 | 2) ;; *) probe_ok=0 ;; esac
  read_value "$dev/ifindex" "$NUM" && ifindex=$VALUE
  read_value "$dev/statistics/tx_packets" "$NUM" && tx=$VALUE
  read_value "$dev/statistics/rx_packets" "$NUM" && rx=$VALUE
fi

# ---- against the previous run ----
baseline=0 tx_delta="" rx_delta="" interval=""
p_tx="${PREV[tx]:-}" p_rx="${PREV[rx]:-}" p_ts="${PREV[ts]:-}"
if [ -n "$tx" ] && [ -n "$rx" ] && [ -n "$ifindex" ] && [ -n "$p_tx" ] && [ -n "$p_rx" ] && [ -n "$p_ts" ] \
  && [ "${PREV[ifindex]:-}" = "$ifindex" ] && [ "$tx" -ge "$p_tx" ] && [ "$rx" -ge "$p_rx" ]; then
  baseline=1
  tx_delta=$((tx - p_tx))
  rx_delta=$((rx - p_rx))
  interval=$((NOW - p_ts))
fi

stuck_runs=0 stuck_rx=0
if [ "$up" = 1 ] && [ "$ping_rc" -eq 1 ] && [ "$baseline" = 1 ] && [ "$tx_delta" -eq 0 ]; then
  p_runs="${PREV[stuck_runs]:-0}" p_srx="${PREV[stuck_rx]:-0}"
  stuck_runs=$((p_runs + 1))
  stuck_rx=$((p_srx + rx_delta))
fi
wedged=0
[ "$stuck_runs" -ge "$WEDGE_RUNS" ] && [ "$stuck_rx" -gt 0 ] && wedged=1

# ---- say what changed (the previous values default to "healthy", so the first run reports only trouble) ----
link="$IFACE -> $PEER"
if [ "$present" != "${PREV[present]:-1}" ]; then
  if [ "$present" = 1 ]; then log 5 "$IFACE is back in $SYSFS"; else log 4 "$IFACE is not in $SYSFS: no storage link"; fi
fi
if [ "$present" = 1 ] && [ "$up" != "${PREV[up]:-1}" ]; then
  if [ "$up" = 1 ]; then log 5 "$IFACE is up"; else log 4 "$IFACE is not up (operstate '$operstate', carrier $carrier)"; fi
fi
if [ "$present" = 1 ] && [ "$ping_rc" != "${PREV[ping_rc]:-0}" ]; then
  case "$ping_rc" in
    0) log 5 "ping $link answers again" ;;
    1) log 4 "ping $link failed: sent, no reply (ping exit 1)" ;;
    2) log 4 "ping $link could not send (ping exit $ping_rc; no IPv4 address or route on $IFACE?): a flat tx proves nothing then, so these runs do not count towards a wedge" ;;
    *) log 3 "ping $link did not run (exit $ping_rc: 124 = hung past its timeout, 126/127 = not runnable or missing): the detector cannot judge the link (probe_ok 0), so the netdev fallback alert is not muted" ;;
  esac
fi
if [ "$stuck_runs" = 1 ]; then
  log 4 "$IFACE is up but sent nothing in the last ${interval}s while the ping to $PEER got no reply (rx +$rx_delta); wedge after $WEDGE_RUNS such runs in a row"
fi
if [ "$wedged" = 1 ] && [ "${PREV[wedged]:-0}" = 0 ]; then
  log 3 "TX WEDGE on $link: up with carrier, tx_packets flat for $stuck_runs runs while rx_packets moved +$stuck_rx, ping unanswered. Nothing was changed (alert only). Manual fix and the read-only iSCSI sweep: docs/runbooks/qnap-storage-setup.md \"13. Thunderbolt TX wedge\""
elif [ "$wedged" = 0 ] && [ "${PREV[wedged]:-0}" = 1 ]; then
  log 5 "TX wedge on $link is over (up $up, ping ok $ping_ok, tx +${tx_delta:-?}); sweep the Talos VMs on this host for read-only iSCSI remounts: docs/runbooks/qnap-storage-setup.md \"13. Thunderbolt TX wedge\""
elif [ "$stuck_runs" = "$WEDGE_RUNS" ] && [ "$wedged" = 0 ]; then
  log 4 "$IFACE is up but neither sent nor received for $stuck_runs runs and the ping got no reply: not the TX-wedge signature (the NAS side is silent too)"
fi
if [ "$had_state" = 0 ] && [ "$present" = 1 ] && [ "$up" = 1 ] && [ "$ping_ok" = 1 ]; then
  log 6 "watching $link: up, ping ok"
fi

# ---- remember this run (a failed write only costs the next run its baseline) ----
state="ts $NOW
present $present
up $up
ping_ok $ping_ok
ping_rc $([ "$ping_rc" -ge 0 ] && echo "$ping_rc" || echo 0)
wedged $wedged
stuck_runs $stuck_runs
stuck_rx $stuck_rx"
# A counter that could not be read is left out, so the next run has no baseline rather than a wrong one.
for k in ifindex tx rx; do
  [ -n "${!k}" ] && state+=$'\n'"$k ${!k}"
done
state_write_ok=1
stmp="$STATE.$$"
if mkdir -p "$STATE_DIR" 2> /dev/null && printf '%s\n' "$state" 2> /dev/null > "$stmp" \
  && mv -f "$stmp" "$STATE" 2> /dev/null; then
  :
else
  state_write_ok=0
  rm -f "$stmp" 2> /dev/null
  # The old state goes too: kept, it would be compared again every run, and a streak could never grow past it.
  if rm -f "$STATE" 2> /dev/null && [ ! -e "$STATE" ]; then
    log 4 "cannot write $STATE: removed the old one, so the next run has no previous sample"
  else
    log 3 "cannot write $STATE, nor remove the old one: the next run compares with a stale sample"
  fi
fi

# ---- the textfile ----
L="{iface=\"$IFACE\",peer=\"$PEER\"}"
metric() { printf '# HELP %s %s\n# TYPE %s gauge\n%s%s %s\n' "$1" "$2" "$1" "$1" "$3" "$4"; } # name help labels value
tmp="$DIR/.pve_storage_link.prom.$$"
trap 'rm -f "$tmp"' EXIT
{
  metric pve_storage_link_present "1 when the storage interface exists." "$L" "$present"
  metric pve_storage_link_up "1 when the storage interface is up with carrier." "$L" "$up"
  metric pve_storage_link_ping_ok "1 when one ping to the NAS through the storage interface was answered." "$L" "$ping_ok"
  if [ "$baseline" = 1 ]; then
    metric pve_storage_link_tx_packets_delta "Packets the storage interface sent since the previous run." "$L" "$tx_delta"
    metric pve_storage_link_rx_packets_delta "Packets the storage interface received since the previous run." "$L" "$rx_delta"
    metric pve_storage_link_interval_seconds "Seconds since the previous run (the window of the deltas)." "$L" "$interval"
  fi
  metric pve_storage_link_tx_stuck_runs "Consecutive runs with the link up, the ping failing and tx_packets flat." "$L" "$stuck_runs"
  metric pve_storage_link_wedged "1 when the TX wedge signature held for the configured runs (rx moving, tx flat)." "$L" "$wedged"
  metric pve_storage_link_read_errors "sysfs reads that failed or did not parse in the last run." "" "$errors"
  metric pve_storage_link_state_write_ok "1 when the last run saved its counters for the next run to compare with." "" "$state_write_ok"
  metric pve_storage_link_probe_ok "1 when the last run's ping gave a verdict (exit 0, 1 or 2); 0 when it hung or could not run." "" "$probe_ok"
  metric pve_storage_link_watch_timestamp_seconds "Unix time at which pve-storage-link-watch last wrote this file." "" "$NOW"
} > "$tmp" || {
  log 3 "cannot write $tmp"
  exit 1
}
chmod 0644 "$tmp"
mv -f "$tmp" "$OUT" || {
  log 3 "cannot rename $tmp to $OUT"
  exit 1
}
