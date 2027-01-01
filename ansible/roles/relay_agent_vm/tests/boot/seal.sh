#!/bin/bash
# Makes the converged container ready for its FIRST boot. Runs inside the boot container, before systemd is started
# (../test-boot-docker.sh). The image's own units, rules, drop-ins and presets stay as the role left them.
#
# Three things are not the image's, and each is only what a container cannot have:
#   * the two lines of a unit that name the workspace DISK. The mount becomes a tmpfs; its order stays the unit's;
#   * the programs that talk to a hub, a holder or a harness: stand-ins, so that the units, their order and their
#     sandboxes are what is tried. The redemption writes the files the real one writes;
#   * the enrolment. boot.sh delivers it.
set -eu

if [ -f /etc/relay-agent-vm-boot-chain ]; then
  for program in relay-connector relay-holder; do
    printf '#!/bin/sh\nexec sleep infinity\n' > "/opt/relay/bin/$program"
    chmod 0755 "/opt/relay/bin/$program"
  done
  printf 'setInterval(() => {}, 1e6);\n' > /opt/relay/runtime/vm-guest-launch.mjs
  : > /opt/relay/runtime/vm-guest-workspace-init.mjs
  cat > /opt/relay/runtime/vm-guest-redeem.mjs << 'JS'
import fs from "node:fs";
const run = "/run/relay/";
const step = process.argv[2];
if (step === "--take") {
  fs.copyFileSync(run + "bootstrap/enrolment.json", run + "enrolment/bootstrap.json");
  fs.chownSync(run + "enrolment/bootstrap.json", 2000, 2000);
  fs.unlinkSync(run + "bootstrap/enrolment.json");
} else if (step === "--await-ready") {
  for (let i = 0; i < 100 && !fs.existsSync(run + "enrolment/ready"); i++) await new Promise((done) => setTimeout(done, 100));
  process.exitCode = fs.existsSync(run + "enrolment/ready") ? 0 : 1;
} else {
  fs.writeFileSync(run + "router/credential", "stand-in");
  fs.writeFileSync(run + "state/connector.json", "{}");
  fs.writeFileSync(run + "bus/key", "stand-in");
  fs.writeFileSync(run + "pin/environment", "RELAY_URL=https://relay-hub.invalid\n");
  fs.writeFileSync(run + "enrolment/ready", "");
  setInterval(() => {}, 1e6);
}
JS
fi
units=/usr/lib/systemd/system
sed -e '/^\(BindsTo\|Requires\)=dev-disk/d' -e 's/ dev-disk[^ ]*\.device//' -e 's/^What=.*/What=tmpfs/' -e 's/^Type=.*/Type=tmpfs/' \
  "$units/workspace.mount" > /etc/systemd/system/workspace.mount
sed -e '/^\(BindsTo\|Requires\|After\)=dev-disk/d' -e '/^DeviceAllow=/d' "$units/relay-workspace-init.service" \
  > /etc/systemd/system/relay-workspace-init.service

find /etc/systemd/system -type l | sort > /etc/relay-agent-vm-boot-links
# The mark of a sealed image, as scripts/relay-agent-vm-build-guest.sh writes it: systemd takes this for a first boot.
printf 'uninitialized\n' > /etc/machine-id
rm -f /var/lib/dbus/machine-id
