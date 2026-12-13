#!/bin/bash
# The pve_base storage_link_watch converge cases. Runs INSIDE the test container (systemd as PID 1), started by
# ../test-storage-link-watch-converge-docker.sh, which mounts the repo at /repo and this directory at /t.
# The link is a veth pair in the container's own network namespace: tbtest0 (10.99.0.1) here, its peer in the
# namespace `nas` (10.99.0.254). The wedge is `tc qdisc ... netem loss 100%` on tbtest0, which drops every outgoing
# packet before the driver counts it, while a ping from the NAS side keeps packets arriving.
# Exit 1 if any case fails.
# `A && ok || bad` is safe here: ok only echoes. teardown runs from the EXIT trap.
# shellcheck disable=SC2015,SC2329
set -u
export PATH=/opt/ansible/bin:$PATH ANSIBLE_ROLES_PATH=/work/ansible/roles ANSIBLE_NOCOLOR=1
export ANSIBLE_STDOUT_CALLBACK=default ANSIBLE_CALLBACK_RESULT_FORMAT=yaml ANSIBLE_LOCALHOST_WARNING=False
rm -rf /work && mkdir -p /work && cp -R /repo/ansible /work/

TF=/var/lib/prometheus/node-exporter
SVC=pve-storage-link-watch.service
L='\{iface="tbtest0",peer="10.99.0.254"\}'
# The inventory's variables, as ai-node2 has them (tb) and as ai-node3 has them (eth).
ON='{"storage_role": "tb", "storage_iface": "tbtest0", "qnap_peer_ip": "10.99.0.254"}'
OFF='{"storage_role": "eth", "storage_iface": "enp99s0", "qnap_peer_ip": "10.99.1.254"}'
NASPING=""
teardown() {
  [ -n "$NASPING" ] && kill "$NASPING" 2> /dev/null
  ip netns del nas 2> /dev/null
  ip link del tbtest0 2> /dev/null
}
trap teardown EXIT
fail=0
ok() { echo "PASS: $*"; }
bad() {
  echo "FAIL: $*"
  fail=1
}
eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: expected '$2', got '$3'"; fi; }
exists() { [ -e "$1" ] && echo present || echo absent; }
run() {
  local label=$1 vars=$2 rc
  shift 2
  ansible-playbook -i localhost, /t/play.yml -e "$vars" "$@" > "/tmp/run-$label.log" 2>&1
  rc=$?
  RECAP=$(grep -E '^localhost +:' "/tmp/run-$label.log" | tail -1)
  echo "== $label: rc=$rc  $RECAP"
  return $rc
}
show() { tail -40 "/tmp/run-$1.log"; }
changed() { sed -nE 's/.*changed=([0-9]+).*/\1/p' <<< "$RECAP"; }
metric() { sed -nE "s|^$1 (.*)$|\1|p" "$TF/pve_storage_link.prom" 2> /dev/null; }
check() { # one run of the unit, under its hardening
  # Runs by hand come faster than systemd's start limit (5 in 10 s); the 30-s timer never gets near it.
  systemctl reset-failed "$SVC" 2> /dev/null
  systemctl start "$SVC"
  eq "the unit run succeeded" "success 0" "$(systemctl show -p Result --value "$SVC") $(systemctl show -p ExecMainStatus --value "$SVC")"
}
journal() { journalctl -u pve-storage-link-watch --no-pager -o cat "$@"; }

# ---- the link ----
ip netns add nas
ip link add tbtest0 type veth peer name nasport
ip link set nasport netns nas
ip addr add 10.99.0.1/24 dev tbtest0
ip link set tbtest0 up
ip netns exec nas ip addr add 10.99.0.254/24 dev nasport
ip netns exec nas ip link set lo up
ip netns exec nas ip link set nasport up
sleep 1
ping -n -q -c 1 -W 2 -I tbtest0 10.99.0.254 > /dev/null && ok "the test link answers" || { bad "the test link is not up"; exit 1; }
tc qdisc add dev tbtest0 root netem loss 100% 2> /tmp/tc.log && tc qdisc del dev tbtest0 root \
  || { cat /tmp/tc.log; bad "tc netem is not available in this kernel"; exit 1; }

# ---- --check, apply, idempotence ----
run check-fresh "$ON" --check --diff || { bad "fresh --check failed"; show check-fresh; }
eq "fresh --check wrote no unit" absent "$(exists /etc/systemd/system/pve-storage-link-watch.timer)"
run apply "$ON" || { bad "apply failed"; show apply; }
eq "the script is the role's" "" "$(cmp /work/ansible/roles/pve_base/files/pve-storage-link-watch.sh /usr/local/sbin/pve-storage-link-watch)"
eq "timer enabled and active" "enabled active" "$(systemctl is-enabled pve-storage-link-watch.timer) $(systemctl is-active pve-storage-link-watch.timer)"
eq "the enabled marker" "pve_storage_link_watch_enabled 1" "$(grep -v '^#' "$TF/pve_storage_link_watch_enabled.prom")"
eq "the interface comes from storage_iface" 1 "$(grep -c '^Environment=PVE_STORAGE_LINK_IFACE=tbtest0$' /etc/systemd/system/$SVC)"
eq "the NAS address comes from qnap_peer_ip" 1 "$(grep -c '^Environment=PVE_STORAGE_LINK_PEER=10.99.0.254$' /etc/systemd/system/$SVC)"
run again "$ON" || { bad "second apply failed"; show again; }
eq "second apply changes nothing" 0 "$(changed)"
run check-after "$ON" --check --diff || { bad "--check after apply failed"; show check-after; }
eq "--check after apply changes nothing" 0 "$(changed)"

# ---- a changed timer unit is applied (restarted), not left on the old schedule ----
TIMER=/etc/systemd/system/pve-storage-link-watch.timer
sed -i 's/^OnUnitActiveSec=.*/OnUnitActiveSec=10min/' "$TIMER"
systemctl daemon-reload && systemctl restart pve-storage-link-watch.timer
before=$(systemctl show -p ActiveEnterTimestampMonotonic --value pve-storage-link-watch.timer)
sleep 1
run timer-changed "$ON" || { bad "apply after a timer change failed"; show timer-changed; }
eq "the timer unit is the role's again" 1 "$(grep -c '^OnUnitActiveSec=30s$' "$TIMER")"
after=$(systemctl show -p ActiveEnterTimestampMonotonic --value pve-storage-link-watch.timer)
[ -n "$after" ] && [ "$after" != "$before" ] && ok "the changed timer was restarted" \
  || bad "the changed timer was not restarted (active since $before, still $after)"
run timer-again "$ON" || { bad "apply after the restart failed"; show timer-again; }
eq "an unchanged timer is not restarted" 0 "$(changed)"

# From here the unit is run by hand, so the timer's own runs do not interleave with the cases.
systemctl stop pve-storage-link-watch.timer
for _ in $(seq 1 20); do systemctl is-active -q "$SVC" || break; sleep 0.5; done
rm -f /run/pve-storage-link-watch/state
journalctl --rotate > /dev/null 2>&1; journalctl --vacuum-time=1s > /dev/null 2>&1
carrier_changes=$(cat /sys/class/net/tbtest0/carrier_changes)
ifindex=$(cat /sys/class/net/tbtest0/ifindex)

# ---- a healthy link ----
check
eq "up" 1 "$(metric "pve_storage_link_up$L")"
eq "the ping answers" 1 "$(metric "pve_storage_link_ping_ok$L")"
eq "not wedged" 0 "$(metric "pve_storage_link_wedged$L")"
eq "no deltas on the first run" "" "$(metric "pve_storage_link_tx_packets_delta$L")"
check
tx=$(metric "pve_storage_link_tx_packets_delta$L")
[ -n "$tx" ] && [ "$tx" -ge 1 ] && ok "the run's own ping moved tx (+$tx)" || bad "tx did not move on a healthy link: '$tx'"
eq "not stuck" 0 "$(metric "pve_storage_link_tx_stuck_runs$L")"
eq "the file is readable by node_exporter" 644 "$(stat -c %a "$TF/pve_storage_link.prom")"
journal | grep -q "watching tbtest0 -> 10.99.0.254: up, ping ok" && ok "the journal says it is watching" \
  || bad "no start line in the journal"

# ---- the wedge: tbtest0 sends nothing, the NAS side keeps sending ----
tc qdisc add dev tbtest0 root netem loss 100%
ip netns exec nas ping -n -q -i 0.2 10.99.0.1 > /dev/null 2>&1 &
NASPING=$!
# A packet the kernel sent between the last healthy read and the qdisc may make the first run not stuck, so the
# wedge must come within WEDGE_RUNS (3) + 1 runs, exactly when the streak reaches 3, and never before.
wedged_at=""
for i in 1 2 3 4 5; do
  check
  w=$(metric "pve_storage_link_wedged$L")
  s=$(metric "pve_storage_link_tx_stuck_runs$L")
  echo "   wedge run $i: stuck_runs=$s wedged=$w tx+$(metric "pve_storage_link_tx_packets_delta$L") rx+$(metric "pve_storage_link_rx_packets_delta$L")"
  if [ "$w" = 1 ]; then wedged_at=$i; eq "wedged exactly at the third stuck run" 3 "$s"; break; fi
done
[ -n "$wedged_at" ] && [ "$wedged_at" -le 4 ] && ok "wedged after $wedged_at runs" || bad "never wedged (or too late: '$wedged_at')"
eq "the link still says up" 1 "$(metric "pve_storage_link_up$L")"
eq "the ping fails" 0 "$(metric "pve_storage_link_ping_ok$L")"
journal -p err | grep -q "TX WEDGE on tbtest0 -> 10.99.0.254" && ok "the wedge is in the journal at priority err" \
  || bad "the wedge is not in the journal at priority err"
eq "the streak's start is a warning, not an err" 0 "$(journal -p err | grep -c 'sent nothing in the last')"
check
eq "still wedged on the next run" 1 "$(metric "pve_storage_link_wedged$L")"
eq "said once" 1 "$(journal | grep -c 'TX WEDGE on')"

# ---- recovery (the operator's bounce, played here by removing the qdisc) ----
tc qdisc del dev tbtest0 root
kill "$NASPING" 2> /dev/null
NASPING=""
check
eq "not wedged after recovery" 0 "$(metric "pve_storage_link_wedged$L")"
eq "the ping answers again" 1 "$(metric "pve_storage_link_ping_ok$L")"
journal | grep -q "TX wedge on tbtest0 -> 10.99.0.254 is over" && ok "the journal says it is over" \
  || bad "no recovery line in the journal"
eq "the detector never changed the link (carrier changes)" "$carrier_changes" "$(cat /sys/class/net/tbtest0/carrier_changes)"
eq "the detector never re-created the link (ifindex)" "$ifindex" "$(cat /sys/class/net/tbtest0/ifindex)"
eq "no permission or read-only complaint under the hardening" 0 \
  "$(journal | grep -ciE 'permission denied|read-only file system|operation not permitted')"
eq "the state lives in the runtime directory" present "$(exists /run/pve-storage-link-watch/state)"

# ---- the role off (a host whose storage link is not Thunderbolt) ----
run disable "$OFF" || { bad "disable failed"; show disable; }
eq "timer gone" absent "$(exists /etc/systemd/system/pve-storage-link-watch.timer)"
eq "unit gone" absent "$(exists /etc/systemd/system/$SVC)"
eq "metrics gone" absent "$(exists "$TF/pve_storage_link.prom")"
eq "marker gone" absent "$(exists "$TF/pve_storage_link_watch_enabled.prom")"
eq "script gone" absent "$(exists /usr/local/sbin/pve-storage-link-watch)"
eq "state gone" absent "$(exists /run/pve-storage-link-watch)"
run disable-again "$OFF" || { bad "second disable failed"; show disable-again; }
eq "a second disable changes nothing" 0 "$(changed)"

[ "$fail" -eq 0 ] && echo "storage_link_watch converge: all cases passed" || echo "storage_link_watch converge: FAILURES"
exit "$fail"
