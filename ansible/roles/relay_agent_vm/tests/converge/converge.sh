#!/bin/bash
# The relay_agent_vm converge cases. Runs INSIDE the test container (a plain ubuntu:24.04, root, no systemd as
# PID 1, not privileged), started by ../test-converge-docker.sh, which mounts the repository at /repo, this
# directory at /t and, when given, the relay repository's deploy/vm-guest at /guest-units. Exit 1 if any case
# fails.
#
# NEEDS THE NETWORK: Ubuntu's archive, PyPI, download.docker.com, deb.nodesource.com, pkgs.k8s.io, the npm
# registry, nodejs.org, github.com release downloads, get.helm.sh and sh.rustup.rs. No credential.
#
# What it shows: the role applies to a bare Ubuntu 24.04; a second run changes nothing; the excluded packages
# and units are gone even though the machine started with an SSH server; the image check and the manifest
# check both report "0 failed"; the image check fails when a key or an excluded package is put back.
# What it cannot show (the container has the runner's kernel): the AppArmor profile loaded, bubblewrap as an
# unprivileged user, dockerd starting on the workspace, the units at boot. Those are the first live VM's (S22).
set -u
export DEBIAN_FRONTEND=noninteractive ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=False
export ANSIBLE_STDOUT_CALLBACK=default ANSIBLE_CALLBACK_RESULT_FORMAT=yaml
ANSIBLE_CORE="${ANSIBLE_CORE:-2.20.0}"

fail=0
ok() { echo "PASS: $*"; }
bad() {
  echo "FAIL: $*"
  fail=1
}
eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: expected '$2', got '$3'"; fi; }
exists() { [ -e "$1" ] || [ -L "$1" ] && echo present || echo absent; }
show() { tail -60 "/tmp/run-$1.log"; }
run() { # $1 label, then ansible-playbook args; leaves the PLAY RECAP line in RECAP
  local label=$1 rc
  shift
  ansible-playbook -i localhost, /t/play.yml -e @/t/vars.yml -e @/tmp/guest-units.yml "$@" > "/tmp/run-$label.log" 2>&1
  rc=$?
  RECAP=$(grep -E '^localhost +:' "/tmp/run-$label.log" | tail -1)
  echo "== $label: rc=$rc  $RECAP"
  return $rc
}
changed() { sed -nE 's/.*changed=([0-9]+).*/\1/p' <<< "$RECAP"; }
pkg_state() { dpkg-query -W -f='${db:Status-Status}' "$1" 2> /dev/null || echo not-installed; }

# ---- a build machine in miniature: Ubuntu 24.04 with an SSH server and its host keys, as the cloud image has ----
apt-get update -q > /dev/null && apt-get install -y -q --no-install-recommends \
  ca-certificates python3 python3-venv systemd openssh-server > /tmp/seed.log 2>&1 || { echo "seed install failed"; tail -20 /tmp/seed.log; exit 1; }
ssh-keygen -A > /dev/null 2>&1
eq "precondition: the machine starts with an SSH server" installed "$(pkg_state openssh-server)"
[ -n "$(ls /etc/ssh/ssh_host_* 2> /dev/null)" ] && ok "precondition: SSH host keys are there" || bad "no SSH host keys to remove"
python3 -m venv /opt/ansible && /opt/ansible/bin/pip install -q "ansible-core==$ANSIBLE_CORE" || { echo "ansible install failed"; exit 1; }
export PATH=/opt/ansible/bin:$PATH ANSIBLE_ROLES_PATH=/work/ansible/roles
rm -rf /work && mkdir -p /work && cp -r /repo/ansible /work/ && cp -r /repo/scripts /work/

# ---- the guest units: the relay repository's when mounted, stand-ins otherwise ----
# The role copies whatever has the pinned hash; it never reads a unit. Stand-ins exercise the same tasks.
UNITS="relay-guest.tmpfiles.conf relay-identity-reset.service workspace.mount relay-bootstrap.path relay-bootstrap.service relay-connector.service relay-holder.service relay-turn-driver.service"
if [ -d /guest-units ] && [ -f /guest-units/workspace.mount ]; then
  SRC=/guest-units
  echo "note: guest units from the mounted relay repository"
else
  SRC=/tmp/guest-units-standin
  mkdir -p "$SRC"
  printf '# stand-in\nd /run/relay 0755 root root -\n' > "$SRC/relay-guest.tmpfiles.conf"
  printf '[Unit]\nDescription=stand-in\n[Service]\nType=oneshot\nExecStart=/bin/true\n[Install]\nWantedBy=sysinit.target\n' > "$SRC/relay-identity-reset.service"
  printf '[Unit]\nDescription=stand-in\n[Mount]\nWhat=/dev/disk/by-label/relay-workspace\nWhere=/workspace\nType=ext4\n[Install]\nWantedBy=multi-user.target\n' > "$SRC/workspace.mount"
  printf '[Unit]\nDescription=stand-in\n[Path]\nPathExists=/run/relay/bootstrap/enrolment.json\nUnit=relay-bootstrap.service\n[Install]\nWantedBy=multi-user.target\n' > "$SRC/relay-bootstrap.path"
  for u in relay-bootstrap.service relay-connector.service relay-holder.service relay-turn-driver.service; do
    printf '[Unit]\nDescription=stand-in\n[Service]\nExecStart=/bin/true\n' > "$SRC/$u"
  done
  echo "note: NO relay repository mounted at /guest-units; stand-in units (the install tasks run, the real files are not read)"
fi
{
  echo "relay_agent_vm_guest_units_source_dir: $SRC"
  echo "relay_agent_vm_guest_units_sha256:"
  for u in $UNITS; do echo "  $u: $(sha256sum "$SRC/$u" | cut -d' ' -f1)"; done
} > /tmp/guest-units.yml

# ---- refused before anything is installed ----
ansible-playbook -i localhost, /t/play.yml -e @/t/vars.yml > /tmp/run-nopins.log 2>&1 \
  && bad "a build without the guest units' hashes was accepted" || ok "a build without the guest units' hashes is refused"
eq "and it installed nothing" not-installed "$(pkg_state docker-ce)"
sed 's/[0-9a-f]\{64\}$/0000000000000000000000000000000000000000000000000000000000000000/' /tmp/guest-units.yml > /tmp/guest-units-wrong.yml
ansible-playbook -i localhost, /t/play.yml -e @/t/vars.yml -e @/tmp/guest-units-wrong.yml -t relay_agent_vm_guest_units > /tmp/run-wronghash.log 2>&1 \
  && bad "a guest unit with another hash was installed" || ok "a guest unit whose hash is not the pinned one is refused"
eq "and no unit was copied" absent "$(exists /usr/lib/systemd/system/relay-bootstrap.path)"
run badpool -t relay_agent_vm_docker -e '{"relay_agent_vm_docker_address_pools": [{"base": "192.168.0.0/20", "size": 24}]}' \
  && bad "a Docker pool on the LAN was accepted" || ok "a Docker pool that overlaps the LAN is refused"
run nopool -t relay_agent_vm_docker -e '{"relay_agent_vm_docker_address_pools": []}' \
  && bad "an image without a Docker pool was accepted" || ok "an image without a pinned Docker pool is refused"
run segpool -t relay_agent_vm_docker -e relay_agent_vm_segment_cidr=10.251.7.0/24 \
  && bad "a Docker pool on the agent segment was accepted" || ok "a Docker pool that overlaps the agent segment is refused"

# ---- apply ----
run apply || { bad "apply failed"; show apply; }
for p in openssh-server openssh-sftp-server ttyd caddy cloudflared; do
  eq "excluded package $p" not-installed "$(pkg_state "$p")"
done
for u in ssh.service ssh.socket sshd.service ttyd.service caddy.service cloudflared.service; do
  eq "excluded unit $u" "absent absent" "$(exists "/usr/lib/systemd/system/$u") $(exists "/etc/systemd/system/$u")"
done
for c in sshd ttyd caddy cloudflared; do
  command -v "$c" > /dev/null 2>&1 && bad "excluded command $c is on PATH" || ok "no command $c"
done
eq "no SSH host key left" "" "$(ls /etc/ssh/ssh_host_* 2> /dev/null)"
grep -q 'relay-agent-vm-image-check: [0-9]* checks, 0 failed' /tmp/run-apply.log && ok "the image check reports 0 failed in the run" || { bad "no '0 failed' from the image check"; show apply; }
grep -q 'tools-parity: [0-9]* tools checked, 0 failed' /tmp/run-apply.log && ok "the manifest check reports 0 failed in the run" || { bad "no '0 failed' from the manifest check"; show apply; }
eq "the relay user's numbers" "2000:2000" "$(id -u relay 2> /dev/null):$(id -g relay 2> /dev/null)"
eq "daemon.json: data-root, pool, image store" "/workspace/docker 10.251.0.0/16 24 False" \
  "$(python3 -c 'import json; d=json.load(open("/etc/docker/daemon.json")); p=d["default-address-pools"][0]; print(d["data-root"], p["base"], p["size"], d["features"]["containerd-snapshotter"])' 2>&1)"
pgrep -x dockerd > /dev/null && bad "dockerd was started on the build machine" || ok "dockerd was not started"
eq "dockerd left nothing on the root disk" "" "$(find /var/lib/docker -mindepth 1 2> /dev/null | head -1)"
eq "the build guard is gone" absent "$(exists /usr/sbin/policy-rc.d)"
for u in sysinit.target.wants/relay-identity-reset.service multi-user.target.wants/workspace.mount multi-user.target.wants/relay-bootstrap.path multi-user.target.wants/docker.service; do
  eq "enabled: $u" present "$(exists "/etc/systemd/system/$u")"
done
eq "the bwrap profile parses" 0 "$(apparmor_parser --skip-kernel-load -Q /etc/apparmor.d/bwrap-userns > /dev/null 2>&1; echo $?)"
eq "tools-parity is on PATH" /usr/local/bin/tools-parity "$(command -v tools-parity)"
eq "the harness units' PATH names the npm prefix" 1 "$(grep -c '^Environment=PATH=/home/relay/.npm-global/bin:' /etc/systemd/system/relay-holder.service.d/10-relay-agent-vm-toolchain.conf)"

# ---- idempotence ----
run again || { bad "second apply failed"; show again; }
eq "a second apply changes nothing" 0 "$(changed)"

# ---- the two checks on their own, and that the image check can fail ----
/usr/local/sbin/relay-agent-vm-image-check > /tmp/check-ok.log 2>&1
eq "image check alone: exit 0" 0 $?
runuser -u relay -- env HOME=/home/relay /usr/local/bin/tools-parity --check > /tmp/parity.log 2>&1
eq "manifest check alone, as relay: exit 0" 0 $?
tail -1 /tmp/parity.log
mkdir -p /home/relay/.ssh && : > /home/relay/.ssh/authorized_keys
/usr/local/sbin/relay-agent-vm-image-check > /tmp/check-key.log 2>&1
eq "image check with a user key: exit 1" 1 $?
grep -q '^FAIL  no user key or credential file: /home/relay/.ssh/authorized_keys' /tmp/check-key.log && ok "and it names the file" || { bad "the key was not named"; cat /tmp/check-key.log; }
rm -rf /home/relay/.ssh
apt-get install -y -q --no-install-recommends openssh-server > /dev/null 2>&1
/usr/local/sbin/relay-agent-vm-image-check > /tmp/check-ssh.log 2>&1
eq "image check with the SSH server back: exit 1" 1 $?
run heal -t relay_agent_vm_exclusions,relay_agent_vm_checks || { bad "the role did not purge the SSH server again"; show heal; }
eq "and the role purges it again" not-installed "$(pkg_state openssh-server)"
/usr/local/sbin/relay-agent-vm-image-check --require-release-content > /tmp/check-release.log 2>&1
eq "image check --require-release-content without release files: exit 1" 1 $?
/usr/local/sbin/relay-agent-vm-image-check --sealed > /tmp/check-sealed.log 2>&1
eq "image check --sealed on an unsealed machine: exit 1" 1 $?

# ---- Playwright's own list, when a version is given ----
# `playwright install-deps --dry-run` prints the apt-get line it would run. Every package on it must be
# installed, or vars/main.yml's list is behind that Playwright version.
if [ -n "${PLAYWRIGHT_VERSION:-}" ]; then
  wanted=$(runuser -u relay -- env HOME=/home/relay npm_config_update_notifier=false npx -y "playwright@$PLAYWRIGHT_VERSION" install-deps --dry-run chromium firefox webkit 2> /dev/null \
    | sed -n 's/.*apt-get install -y --no-install-recommends \(.*\)"$/\1/p' | tail -1)
  if [ -z "$wanted" ]; then
    bad "playwright@$PLAYWRIGHT_VERSION install-deps --dry-run printed no apt-get line"
  else
    missing=""
    for p in $wanted; do [ "$(pkg_state "$p")" = installed ] || missing="$missing $p"; done
    eq "every library playwright@$PLAYWRIGHT_VERSION asks for is installed" "" "$missing"
  fi
else
  echo "NOT RUN: the Playwright library list was not compared with a Playwright release (set PLAYWRIGHT_VERSION)"
fi

[ "$fail" -eq 0 ] && echo "relay_agent_vm converge: all cases passed" || echo "relay_agent_vm converge: FAILURES"
exit "$fail"
