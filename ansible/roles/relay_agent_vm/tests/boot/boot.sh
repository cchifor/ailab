#!/bin/bash
# The cases of the first boot of the sealed image. Runs INSIDE the booted container, next to its systemd
# (../test-boot-docker.sh). Exit 1 if any case fails.
set -u
fail=0
ok() { echo "PASS: $*"; }
bad() {
  echo "FAIL: $*"
  fail=1
}
eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: expected '$2', got '$3'"; fi; }
state() { systemctl show -p "$1" --value "$2"; }
of() { stat -c '%n %a %U:%G' "$1" 2>&1; }

# ---- the boot itself ----
for _ in $(seq 120); do
  said=$(systemctl is-system-running 2> /dev/null)
  case "$said" in running | degraded) break ;; esac
  sleep 1
done
case "$said" in running | degraded) ok "the boot ends ($said)" ;; *) bad "the boot did not end in 120 s ($said): $(systemctl list-jobs --no-legend | head -5 | tr '\n' ';')" ;; esac
grep -qx uninitialized /etc/machine-id && bad "systemd did not take this for a first boot" || ok "systemd took this for a first boot"
eq "no unit is in an ordering cycle" "" "$(systemd-analyze verify --man=no multi-user.target 2>&1 | grep -E 'ordering cycle|to break' | head -3)"
eq "and the boot broke none" "" "$(journalctl -b --no-pager 2> /dev/null | grep -E 'ordering cycle|deleted to break' | head -3)"

# ---- the first boot enabled nothing ----
find /etc/systemd/system -type l | sort > /tmp/links
eq "the first boot enabled no unit" "" "$(comm -13 /etc/relay-agent-vm-boot-links /tmp/links | paste -sd' ')"
eq "and disabled none" "" "$(comm -23 /etc/relay-agent-vm-boot-links /tmp/links | paste -sd' ')"
# Without the preset pass nothing in /etc enables it: netplan's generator has to, or the VM has no network.
case " $(state WantedBy systemd-networkd.service) " in
  *" multi-user.target "* | *" network-online.target "*) ok "the network file makes systemd-networkd part of the boot" ;;
  *) bad "nothing starts systemd-networkd: WantedBy is '$(state WantedBy systemd-networkd.service)'" ;;
esac
# No link enables the guest agent, and a container has no channel for it, so WantedBy is empty here in a good image too. What can be
# asked: its unit is there and not masked, and so is the udev rule of its package, which starts it when the channel appears.
rule=60-qemu-guest-agent.rules
eq "the guest agent's unit is there and not masked" loaded "$(state LoadState qemu-guest-agent.service)"
eq "a udev rule starts it when its channel appears" "/usr/lib/udev/rules.d/$rule" \
  "$(grep -lE '^[^#]*SYSTEMD_WANTS.*qemu-guest-agent\.service' "/usr/lib/udev/rules.d/$rule" 2>&1)"
eq "and no file goes before that rule" "" "$(find /etc/udev/rules.d /run/udev/rules.d /usr/local/lib/udev/rules.d -name "$rule" 2> /dev/null)"

# ---- and nothing upgrades the machine by itself ----
off=$(python3 -c 'import json; print(*json.load(open("/usr/local/lib/relay-agent-vm/image-check.json"))["units_off"])')
for unit in ${off:-the-list-is-empty}; do
  eq "$unit is off" "masked inactive" "$(state LoadState "$unit") $(state ActiveState "$unit")"
done
echo "note: the timers that are on: $(systemctl list-timers --no-legend --plain | grep -oE '[^ ]+\.timer' | sort | paste -sd' ')"

# ---- the directories that systemd-tmpfiles-setup makes ----
eq "systemd-tmpfiles-setup.service is done" active "$(state ActiveState systemd-tmpfiles-setup.service)"
while read -r kind path mode user group _; do
  [ "$kind" = d ] || continue
  eq "$path" "$path ${mode#0} $user:$group" "$(of "$path")"
done < <(cat /usr/lib/tmpfiles.d/relay-guest.conf /etc/tmpfiles.d/relay-agent-vm-probe.conf)
eq "the probe's path unit watches" "active waiting" "$(state ActiveState relay-agent-vm-probe.path) $(state SubState relay-agent-vm-probe.path)"

# ---- the chain, with the relay repository's units ----
if [ ! -f /etc/relay-agent-vm-boot-chain ]; then
  echo "NOT RUN: the chain from an enrolment to relay-turn-driver.service (the units are stand-ins, no relay release was given)"
else
  eq "/run/relay/bootstrap is root's alone" "/run/relay/bootstrap 700 root:root" "$(of /run/relay/bootstrap)"
  eq "the workspace is mounted" active "$(state ActiveState workspace.mount)"
  eq "the bootstrap waits for an enrolment" "active waiting" "$(state ActiveState relay-bootstrap.path) $(state SubState relay-bootstrap.path)"
  eq "and nothing of the chain runs before one" "inactive inactive inactive inactive" \
    "$(for u in bootstrap connector holder turn-driver; do state ActiveState "relay-$u.service"; done | paste -sd' ')"
  # As the guest agent delivers it: a file moved into place.
  printf '{}\n' > /run/relay/bootstrap/.new && chmod 0600 /run/relay/bootstrap/.new && mv /run/relay/bootstrap/.new /run/relay/bootstrap/enrolment.json
  for _ in $(seq 40); do
    [ "$(state ActiveState relay-turn-driver.service)" = active ] && break
    sleep 1
  done
  for u in bootstrap connector holder turn-driver; do
    eq "relay-$u.service runs after the enrolment" "active running success" \
      "$(state ActiveState "relay-$u.service") $(state SubState "relay-$u.service") $(state Result "relay-$u.service")"
  done
  eq "relay-bootstrap.service started once" 0 "$(state NRestarts relay-bootstrap.service)"
  [ "$fail" -eq 0 ] || journalctl -b --no-pager -u 'relay-*' | tail -40
fi

[ "$fail" -eq 0 ] && echo "relay_agent_vm boot: all cases passed" || echo "relay_agent_vm boot: FAILURES"
exit "$fail"
