#!/bin/bash
# The relay_agent_vm converge cases. Runs INSIDE the test container (a plain ubuntu:24.04, root, no systemd as
# PID 1, not privileged), started by ../test-converge-docker.sh, which mounts the repository at /repo, this
# directory at /t and, when given, an unpacked relay release at /relay. Exit 1 if any case fails.
#
# NEEDS THE NETWORK: Ubuntu's archive, PyPI (with ANSIBLE_CORE alone), download.docker.com, deb.nodesource.com, pkgs.k8s.io, the npm
# registry, nodejs.org, github.com release downloads, get.helm.sh and static.rust-lang.org. No credential.
#
# What it shows: the role applies to a bare Ubuntu 24.04; a second run changes nothing; a run after one that ended in the
# middle of an install finishes it and leaves none of its downloads; the excluded packages and units are gone even though the
# machine started with an SSH server and cloud-init, and so is what a first boot of cloud-init made (first-boot.sh); Ubuntu's own
# upgrades are off, also after their packages were installed once more; the image check and the manifest check both report "0 failed";
# the image check fails when a key, an excluded package or one of those upgrades is put back, and the role when the launcher would
# start another fd.
# Plan D13, each item asserted below: zram configured at half of memory and no disk swap; no cache disk by
# default, so no mount unit and nothing Docker waits for, and with relay_agent_vm_cache_disk the mount unit by
# label, enabled, with Docker requiring it; no OpenBao client and no `cred` helper; cloud-init purged, its leftovers gone and its two off switches in place.
# The parity probe's runner, its directories' rule and its path unit are there, and only the path unit is enabled.
# The image contract: every path of the relay release as the release's own list has it, its units enabled where it
# enables them; the hub's CA; the programs the guest programs run; and claude, codex, pi, fd and rg started from the
# guest launcher's own PATH. The image check fails when one of them is taken away or changed.
# The units at boot are the next test's: this script leaves the image for ../test-boot-docker.sh.
# What it cannot show (the container has the runner's kernel): the AppArmor profile loaded, bubblewrap as an
# unprivileged user, dockerd starting with or without a cache disk, a probe run, a zram device
# of half of MemTotal, the zram and virtio_balloon modules in the image's kernel, an address from DHCP without
# cloud-init. Those are the real build's (S18a) and the first live VM's (S22).
set -u
export DEBIAN_FRONTEND=noninteractive ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=False
export ANSIBLE_STDOUT_CALLBACK=default ANSIBLE_CALLBACK_RESULT_FORMAT=yaml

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
  ansible-playbook -i localhost, /t/play.yml -e @/t/vars.yml -e @/tmp/release.yml "$@" > "/tmp/run-$label.log" 2>&1
  rc=$?
  RECAP=$(grep -E '^localhost +:' "/tmp/run-$label.log" | tail -1)
  echo "== $label: rc=$rc  $RECAP"
  return $rc
}
changed() { sed -nE 's/.*changed=([0-9]+).*/\1/p' <<< "$RECAP"; }
pkg_state() { dpkg-query -W -f='${db:Status-Status}' "$1" 2> /dev/null || echo not-installed; }

# ---- a build machine in miniature: Ubuntu 24.04 with an SSH server, its host keys and cloud-init, as the cloud
# ---- image has, and what cloud-init leaves on a machine it has configured ----
apt-get update -q > /dev/null && apt-get install -y -q --no-install-recommends \
  ca-certificates python3 python3-yaml systemd systemd-sysv dbus openssh-server cloud-init unattended-upgrades > /tmp/seed.log 2>&1 || { echo "seed install failed"; tail -20 /tmp/seed.log; exit 1; }
ssh-keygen -A > /dev/null 2>&1
eq "precondition: the machine starts with an SSH server" installed "$(pkg_state openssh-server)"
[ -n "$(ls /etc/ssh/ssh_host_* 2> /dev/null)" ] && ok "precondition: SSH host keys are there" || bad "no SSH host keys to remove"
eq "precondition: the machine starts with cloud-init" installed "$(pkg_state cloud-init)"
eq "precondition: the machine starts with Ubuntu's own upgrades on" "enabled enabled enabled" \
  "$(systemctl is-enabled apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service 2>&1 | paste -sd' ')"
# cloud-init's own first boot, with the build VM's user-data. Nobody gave it a key, and it makes the files for one all the same.
bash /t/first-boot.sh || { echo "cloud-init's first boot could not be made"; tail -20 /tmp/first-boot.log; exit 1; }
keyfiles() { stat -c '%n %s' /root/.ssh/authorized_keys /home/ubuntu/.ssh/authorized_keys 2> /dev/null | paste -sd' '; }
eq "precondition: cloud-init made an empty authorized_keys, for root and for its default user" \
  "/root/.ssh/authorized_keys 0 /home/ubuntu/.ssh/authorized_keys 0" "$(keyfiles)"
eq "precondition: cloud-init made its default user, with a sudo rule" "/home/ubuntu 1" \
  "$(getent passwd ubuntu | cut -d: -f6) $(grep -c '^ubuntu ' /etc/sudoers.d/90-cloud-init-users 2> /dev/null)"
eq "precondition: cloud-init's network file and state directory" "present present" "$(exists /etc/netplan/50-cloud-init.yaml) $(exists /var/lib/cloud/instance)"
eq "precondition: nothing says that systemd runs in this container" absent "$(exists /run/systemd/system)"
[ "$fail" -eq 0 ] || tail -40 /tmp/first-boot.log
# Ubuntu's own ansible-core, as the build VM installs it (the build seed's packages); another version on request.
if [ -z "${ANSIBLE_CORE:-}" ]; then
  apt-get install -y -q --no-install-recommends ansible-core > /tmp/seed-ansible.log 2>&1 || { echo "ansible install failed"; tail -20 /tmp/seed-ansible.log; exit 1; }
else
  apt-get install -y -q --no-install-recommends python3-venv > /dev/null 2>&1 && python3 -m venv /opt/ansible \
    && /opt/ansible/bin/pip install -q "ansible-core==$ANSIBLE_CORE" || { echo "ansible install failed"; exit 1; }
  export PATH=/opt/ansible/bin:$PATH
fi
export ANSIBLE_ROLES_PATH=/work/ansible/roles
echo "note: $(ansible-playbook --version | head -1)"
rm -rf /work && mkdir -p /work && cp -r /repo/ansible /work/ && cp -r /repo/scripts /work/

# ---- the relay release: the mounted one, a made-up one otherwise ----
role_list() { # $1 a list of vars/main.yml, then the fields to print, one entry per line, `-` for a missing field
  python3 - /repo/ansible/roles/relay_agent_vm/vars/main.yml "$@" << 'PY'
import sys
import yaml
entries = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))[sys.argv[2]]
assert entries, sys.argv[2]
for entry in entries:
    print(*[entry.get(field, "-") for field in sys.argv[3:]] if sys.argv[3:] else [entry])
PY
}
RELEASE=/relay
if [ -f /relay/release.json ]; then
  echo "note: the relay release $(python3 -c 'import json; print(*json.load(open("/relay/release.json"))["release"].values())')"
elif [ -d /relay ]; then
  echo "/relay is mounted and is not what relay_agent_guest_units.py unpack makes"
  exit 1
else
  # Made up, then pinned, compared and unpacked by the real tool, as a pull request and the build VM do.
  RELEASE=/tmp/release
  digest=$(python3 /work/scripts/tests/relay_guest_release.py /tmp/fetched) \
    && sed -i "s/^  relay_artifact: .*/  relay_artifact: $digest/" /work/ansible/relay-agent-vm-image-inputs.yml \
    && python3 /work/scripts/relay_agent_guest_units.py render --artifact /tmp/fetched \
    && python3 /work/scripts/relay_agent_guest_units.py unpack --from /tmp/fetched/rootfs.tar --into "$RELEASE" \
    || { echo "the made-up release could not be unpacked"; exit 1; }
  echo "note: NO relay release mounted; a made-up one (the install tasks run, the real files are not read)"
fi
echo "relay_agent_vm_release_dir: $RELEASE" > /tmp/release.yml
# One line for each path of the release that the role installs: type, path, mode, sha256 or link target.
python3 - "$RELEASE/release.json" /repo/ansible/roles/relay_agent_vm/vars/main.yml > /tmp/entries.txt << 'PY' || exit 1
import json
import sys
import yaml
left_out = yaml.safe_load(open(sys.argv[2], encoding="utf-8"))["relay_agent_vm_release_not_installed"]
for e in json.load(open(sys.argv[1], encoding="utf-8"))["entries"]:
    if e["path"] not in left_out:
        print(e["type"], e["path"], e["mode"], e.get("sha256") or e.get("target") or "-")
PY
role_list relay_agent_vm_guest_programs path package > /tmp/os-programs.txt || { echo "the role's lists could not be read"; exit 1; }

# Whether a run's log has the phrase. Ansible wraps a long message wherever its line ends.
says() { tr -s '\n ' ' ' < "/tmp/run-$1.log" | grep -qF "$2"; }

# ---- refused before anything is installed ----
ansible-playbook -i localhost, /t/play.yml -e @/t/vars.yml > /tmp/run-norelease.log 2>&1 \
  && bad "a build without a relay release was accepted" || ok "a build without a relay release is refused"
says norelease 'relay_agent_vm_release_dir must name' && ok "and it says why" || { bad "refused for another reason"; show norelease; }
eq "and it installed nothing" not-installed "$(pkg_state docker-ce)"
other_release() { # $1 a name, $2 a statement that changes the list `entries`
  rm -rf "/tmp/release-$1" && cp -R "$RELEASE" "/tmp/release-$1"
  python3 - "/tmp/release-$1/release.json" "$2" << 'PY'
import json
import sys
document = json.load(open(sys.argv[1], encoding="utf-8"))
entries = document["entries"]
exec(sys.argv[2])
json.dump(document, open(sys.argv[1], "w", encoding="utf-8"))
PY
}
other_release outside 'entries.append({"path": "/etc/cron.d/x", "type": "file", "mode": "0644", "owner": "root:root", "sha256": "0" * 64})'
other_release setuid 'next(e for e in entries if e["path"].endswith("/relay-turn.mjs"))["mode"] = "4755"'
other_release owner 'entries[-1]["owner"] = "relay:relay"'
other_release link 'next(e for e in entries if e["type"] == "link")["target"] = "/bin/sh"'
other_release nounit 'entries.remove(next(e for e in entries if e["path"].endswith("/relay-holder.service")))'
for name in outside setuid owner link nounit; do
  run "$name" -t relay_agent_vm_guest_units -e "relay_agent_vm_release_dir=/tmp/release-$name" \
    && bad "a release that does not fit was accepted ($name)" || ok "a release that does not fit is refused ($name)"
  says "$name" 'has an entry outside' && ok "and it says why" || { bad "refused for another reason"; show "$name"; }
done
eq "and nothing was installed below /opt/relay" absent "$(exists /opt/relay)"
# The hub's CA is world-readable in every agent VM: certificates and nothing else.
run noca -t relay_agent_vm_guest_units -e relay_agent_vm_hub_ca_source= \
  && bad "an image without the hub's CA was accepted" || ok "an image without the hub's CA is refused"
cat /repo/kubernetes/apps/relay-researcher/agent/hub-ca/mozilla-ca-bundle.crt > /tmp/ca-with-key.pem
printf -- '-----BEGIN %s KEY-----\nstand-in\n' PRIVATE >> /tmp/ca-with-key.pem
run keyca -t relay_agent_vm_guest_units -e relay_agent_vm_hub_ca_source=/tmp/ca-with-key.pem \
  && bad "a CA file with a private key was accepted" || ok "a CA file with a private key is refused"
eq "and nothing was installed" absent "$(exists /opt/relay)"
run samemount -t relay_agent_vm_cache -e relay_agent_vm_cache_disk=true -e relay_agent_vm_cache_mount=/workspace \
  && bad "a cache disk on the workspace's mount point was accepted" || ok "a cache disk on the workspace's mount point is refused"
run badpool -t relay_agent_vm_docker -e '{"relay_agent_vm_docker_address_pools": [{"base": "192.168.0.0/20", "size": 24}]}' \
  && bad "a Docker pool on the LAN was accepted" || ok "a Docker pool that overlaps the LAN is refused"
run nopool -t relay_agent_vm_docker -e '{"relay_agent_vm_docker_address_pools": []}' \
  && bad "an image without a Docker pool was accepted" || ok "an image without a pinned Docker pool is refused"
run segpool -t relay_agent_vm_docker -e relay_agent_vm_segment_cidr=10.251.7.0/24 \
  && bad "a Docker pool on the agent segment was accepted" || ok "a Docker pool that overlaps the agent segment is refused"

# ---- apply ----
run apply || { bad "apply failed"; show apply; }
for p in openssh-server openssh-sftp-server ttyd caddy cloudflared cloud-init openbao vault; do
  eq "excluded package $p" not-installed "$(pkg_state "$p")"
done
for u in ssh.service ssh.socket sshd.service ttyd.service caddy.service cloudflared.service \
  cloud-init.service cloud-init-local.service cloud-config.service cloud-final.service openbao-agent.service; do
  eq "excluded unit $u" "absent absent absent" "$(exists "/usr/lib/systemd/system/$u") $(exists "/lib/systemd/system/$u") $(exists "/etc/systemd/system/$u")"
done
for c in sshd ttyd caddy cloudflared cloud-init cloud-id bao openbao vault cred; do
  command -v "$c" > /dev/null 2>&1 && bad "excluded command $c is on PATH" || ok "no command $c"
done
# Ubuntu's own upgrades: systemd's own answer for each unit, and the same one after their packages were installed once more.
OFF=$(role_list relay_agent_vm_units_off)
off() { systemctl is-enabled $OFF 2>&1 | sort -u | paste -sd' '; }
eq "every unit of Ubuntu's own upgrades is masked" "5 masked" "$(wc -w <<< "$OFF") $(off)"
apt-get install -y -q --reinstall --no-install-recommends apt unattended-upgrades > /tmp/upgrades.log 2>&1
eq "their packages can still be installed" 0 $?
eq "and that leaves the masks" masked "$(off)"

# ---- plan D13 ----
# cloud-init: purged (above), what it generated is gone, and the two switches that keep it off if it comes back.
eq "cloud-init's network file is gone" absent "$(exists /etc/netplan/50-cloud-init.yaml)"
eq "cloud-init's state directory is gone" absent "$(exists /var/lib/cloud)"
eq "cloud-init's generator is gone" "absent absent" "$(exists /usr/lib/systemd/system-generators/cloud-init-generator) $(exists /lib/systemd/system-generators/cloud-init-generator)"
eq "cloud-init's marker file" present "$(exists /etc/cloud/cloud-init.disabled)"
eq "cloud-init's datasource list is None alone" 1 "$(grep -c '^datasource_list: \[ None \]$' /etc/cloud/cloud.cfg.d/99-relay-agent-vm.cfg 2> /dev/null)"
eq "cloud-init's default user is gone, with its home and its sudo rule" " absent absent" \
  "$(getent passwd ubuntu) $(exists /home/ubuntu) $(exists /etc/sudoers.d/90-cloud-init-users)"
eq "and nothing else names it" "" "$(grep -lE '(^|[:,])ubuntu([:,]|$)' /etc/passwd /etc/group /etc/subuid /etc/subgid; find /var/mail /var/spool/cron /var/lib/systemd/linger -name ubuntu 2> /dev/null)"
eq "cloud-init's setting for the SSH server is gone" absent "$(exists /etc/ssh/sshd_config.d/50-cloud-init.conf)"
eq "no authorized_keys is left" "" "$(keyfiles)"
# The network without cloud-init: the role's own file, DHCP, no address.
eq "the network file is the only one" "60-relay-agent-vm.yaml" "$(ls /etc/netplan 2> /dev/null | tr '\n' ' ' | sed 's/ $//')"
eq "the network file: DHCP and no address" "True False" \
  "$(python3 -c 'import re; t=open("/etc/netplan/60-relay-agent-vm.yaml").read(); print("dhcp4: true" in t, bool(re.search("addresses|macaddress|nameservers|gateway|routes", t)))' 2>&1)"
eq "the network file's mode" 600 "$(stat -c %a /etc/netplan/60-relay-agent-vm.yaml 2> /dev/null)"
# zram at half of memory, and no disk swap.
eq "zram-generator is installed" installed "$(pkg_state systemd-zram-generator)"
eq "zram: one device, half of memory" "[zram0] zram-size = ram / 2" "$(grep -v '^#' /etc/systemd/zram-generator.conf 2> /dev/null | tr '\n' ' ' | sed 's/ $//')"
eq "no disk swap in fstab" "" "$(awk '!/^[[:space:]]*#/ && $3 == "swap"' /etc/fstab 2> /dev/null)"
eq "no swap file" "absent absent" "$(exists /swap.img) $(exists /swapfile)"
eq "no swap unit" "" "$(find /etc/systemd/system /usr/lib/systemd/system -name '*.swap' ! -lname /dev/null 2> /dev/null | head -1)"
eq "nothing blacklists zram or the balloon" "" "$(grep -rlE '^[[:space:]]*(blacklist|install)[[:space:]]+(zram|virtio[_-]balloon)([[:space:]]|$)' /etc/modprobe.d /usr/lib/modprobe.d /lib/modprobe.d 2> /dev/null | head -1)"
# No cache disk by default: the path is a directory of the root disk, and nothing at boot names a disk.
no_cache_disk() { # $1 when
  eq "$1: no cache mount unit and no link to one" "absent absent" \
    "$(exists /etc/systemd/system/cache.mount) $(exists /etc/systemd/system/multi-user.target.wants/cache.mount)"
  eq "$1: docker.service requires no mount" "" "$(grep -rhs '^RequiresMountsFor=' /etc/systemd/system/docker.service.d)"
  eq "$1: docker.service is enabled" present "$(exists /etc/systemd/system/multi-user.target.wants/docker.service)"
}
no_cache_disk "by default"
eq "the cache path is an empty directory on the root disk" "directory " "$(stat -c %F /cache 2> /dev/null) $(find /cache -mindepth 1 2> /dev/null | head -1)"
grep -qE '[[:space:]]/cache[[:space:]]' /proc/mounts && bad "something was mounted on /cache on the build machine" || ok "nothing is mounted on /cache"
# The parity probe: installed, armed by its path unit alone, and its directories come from tmpfiles at boot.
eq "the probe runner" "755 root:root" "$(stat -c '%a %U:%G' /usr/local/sbin/relay-agent-vm-probe-run 2> /dev/null)"
eq "the probe's path unit is enabled and its service is not" "present 0" \
  "$(exists /etc/systemd/system/multi-user.target.wants/relay-agent-vm-probe.path) $(find /etc/systemd/system -path '*.wants/relay-agent-vm-probe.service' | wc -l)"
eq "the probe's units verify" "" "$(systemd-analyze verify /etc/systemd/system/relay-agent-vm-probe.path /etc/systemd/system/relay-agent-vm-probe.service 2>&1 | grep relay-agent-vm-probe)"
systemd-tmpfiles --create /etc/tmpfiles.d/relay-agent-vm-probe.conf
eq "the probe's directories" "request 700 root:root,result 700 root:root,work 750 root:relay,out 700 relay:relay" \
  "$(cd /run/relay-agent-vm-probe 2> /dev/null && stat -c '%n %a %U:%G' request result work out 2> /dev/null | paste -sd,)"
rm -rf /run/relay-agent-vm-probe
eq "no site file: nothing in a relay release reads one" absent "$(exists /etc/relay)"
# No OpenBao client: nothing of one anywhere the dev-worker and openbao_agent roles put it.
for path in /etc/openbao-agent /etc/openbao /etc/vault.d /usr/local/bin/cred /usr/local/bin/bao /home/relay/.vault-token /root/.vault-token; do
  eq "no $path" absent "$(exists "$path")"
done
eq "no openbao-agent user" "" "$(getent passwd openbao-agent)"
eq "no SSH host key left" "" "$(ls /etc/ssh/ssh_host_* 2> /dev/null)"
grep -q 'relay-agent-vm-image-check: [0-9]* checks, 0 failed' /tmp/run-apply.log && ok "the image check reports 0 failed in the run" || { bad "no '0 failed' from the image check"; show apply; }
grep -q 'tools-parity: [0-9]* tools checked, 0 failed' /tmp/run-apply.log && ok "the manifest check reports 0 failed in the run" || { bad "no '0 failed' from the manifest check"; show apply; }
eq "the relay user's numbers" "2000:2000" "$(id -u relay 2> /dev/null):$(id -g relay 2> /dev/null)"
eq "daemon.json: data-root, pool, image store" "/cache/docker 10.251.0.0/16 24 False" \
  "$(python3 -c 'import json; d=json.load(open("/etc/docker/daemon.json")); p=d["default-address-pools"][0]; print(d["data-root"], p["base"], p["size"], d["features"]["containerd-snapshotter"])' 2>&1)"
pgrep -x dockerd > /dev/null && bad "dockerd was started on the build machine" || ok "dockerd was not started"
eq "dockerd left nothing on the root disk" "" "$(find /var/lib/docker -mindepth 1 2> /dev/null | head -1)"
eq "the build guard is gone" absent "$(exists /usr/sbin/policy-rc.d)"
for u in sysinit.target.wants/relay-identity-reset.service multi-user.target.wants/workspace.mount multi-user.target.wants/relay-bootstrap.path multi-user.target.wants/docker.service multi-user.target.wants/relay-agent-vm-probe.path; do
  eq "enabled: $u" present "$(exists "/etc/systemd/system/$u")"
done
for profile in bwrap-userns relay-agent-chromium; do
  eq "the profile $profile parses" 0 "$(apparmor_parser --skip-kernel-load -Q "/etc/apparmor.d/$profile" > /dev/null 2>&1; echo $?)"
done
# The relay release, from its own list.
while read -r kind path mode what; do
  case "$kind" in
    directory) eq "release: $path" "directory $mode root:root" "$(stat -c '%F 0%a %U:%G' "$path" 2> /dev/null)" ;;
    link) eq "release: $path" "$what root:root" "$(readlink "$path") $(stat -c '%U:%G' "$path" 2> /dev/null)" ;;
    *) eq "release: $path" "$what $mode root:root" "$(sha256sum < "$path" 2> /dev/null | cut -d' ' -f1) $(stat -c '0%a %U:%G' "$path" 2> /dev/null)" ;;
  esac
done < /tmp/entries.txt
eq "every unit of the release is linked from where the release links it, and from nowhere else" \
  "$(awk '$1 == "link" && $2 ~ /^\/etc\/systemd\/system\// {print $2}' /tmp/entries.txt | sort | paste -sd' ')" \
  "$(awk '$2 ~ /^\/usr\/lib\/systemd\/system\/[^\/]+$/ {print $2}' /tmp/entries.txt | while read -r u; do find /etc/systemd/system -name "$(basename "$u")"; done | sort | paste -sd' ')"
eq "the build machine keeps its identity until the seal" absent "$(grep -qx uninitialized /etc/machine-id && echo present || echo absent)"
eq "the hub's CA" "$(sha256sum < /repo/kubernetes/apps/relay-researcher/agent/hub-ca/mozilla-ca-bundle.crt | cut -d' ' -f1) 644 root:root" \
  "$(sha256sum < /opt/relay/etc/hub-ca.pem 2> /dev/null | cut -d' ' -f1) $(stat -c '%a %U:%G' /opt/relay/etc/hub-ca.pem 2> /dev/null)"
while read -r path package; do
  eq "program $path is there and executable" yes "$([ -f "$path" ] && [ -x "$path" ] && echo yes || echo no)"
  eq "and its package $package is installed" installed "$(pkg_state "$package")"
done < /tmp/os-programs.txt
echo "note: versions: $(dpkg-query -W -f='${Package} ${Version}; ' nodejs tmux util-linux e2fsprogs fd-find ripgrep)"
# As vm-guest-launch.mjs starts a harness: its own PATH, and an empty home.
LAUNCHER_PATH=$(role_list relay_agent_vm_harness_program_dirs | paste -sd:)
eq "the launcher's PATH" /opt/relay/bin:/usr/local/bin:/usr/bin:/bin "$LAUNCHER_PATH"
install -d -o relay -g relay /tmp/launcher-home
for p in $(role_list relay_agent_vm_harness_programs) $(role_list relay_agent_vm_search_programs name); do
  said=$(cd / && runuser -u relay -- env -i HOME=/tmp/launcher-home PATH="$LAUNCHER_PATH" TERM=dumb "$p" --version 2>&1)
  rc=$?
  version=$(grep -m1 -oE '[0-9]+\.[0-9]+\.[0-9]+' <<< "$said")
  [ "$rc" -eq 0 ] && [ -n "$version" ] && ok "$p starts from the launcher's PATH ($version)" || bad "$p from the launcher's PATH: rc=$rc, $said"
  # The turn driver reads the screens of these versions and of no other.
  named=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["release"]["harness"].get(sys.argv[2], ""))' "$RELEASE/release.json" "$p")
  [ -z "$named" ] || eq "$p is exactly the version the release names" "$named" "$version"
done
rm -rf /tmp/launcher-home
eq "tools-parity is on PATH" /usr/local/bin/tools-parity "$(command -v tools-parity)"
eq "the harness units' PATH names the npm prefix" 1 "$(grep -c '^Environment=PATH=/home/relay/.npm-global/bin:' /etc/systemd/system/relay-holder.service.d/10-relay-agent-vm-toolchain.conf)"

# The first boot: the order of the units, the sandboxes, the presets.
eq "the boot's order has no cycle" "" "$(systemd-analyze verify --man=no multi-user.target 2>&1 | grep -E 'ordering cycle|to break' | head -3)"
eq "the first preset is the release's and disables all" "00-relay-guest.preset disable *" \
  "$(find /etc/systemd/system-preset /usr/lib/systemd/system-preset -name '*.preset' -printf '%f\n' 2> /dev/null | sort | head -1) $(grep -v '^#' /usr/lib/systemd/system-preset/00-relay-guest.preset)"

# ---- idempotence ----
run again || { bad "second apply failed"; show again; }
eq "a second apply changes nothing" 0 "$(changed)"

# ---- a run that ended in the middle of an install, and the role again ----
INSTALLS=relay_agent_vm_harness,relay_agent_vm_toolchains
NPM=/home/relay/.npm-global RUST=$(echo /opt/rust/rustup/toolchains/*-x86_64-unknown-linux-gnu)
downloads_left() { # what the packages and the Rust files came through, as an ended run leaves it
  install -d -o relay -g relay "$NPM/lib/.from-lock/cache"
  install -D -m 0755 /dev/null /var/tmp/relay-agent-vm-rust/rustup-init
}
eq "both installs left their mark" "2 1" \
  "$(find "$NPM/lib/node_modules" -maxdepth 3 -name '.installed-*' | wc -l) $(find "$RUST" -maxdepth 1 -name .installed | wc -l)"
# Codex in its place and not finished by npm; Rust with its compiler and without the rest.
rm -f "$NPM/bin/codex" "$NPM"/lib/node_modules/@openai/codex/.installed-* "$RUST/.installed" "$RUST/bin/cargo"
downloads_left
run cutoff -t "$INSTALLS" || { bad "the role did not finish what an ended run left"; show cutoff; }
eq "codex starts from the launcher's PATH again" 0 \
  "$(cd / && runuser -u relay -- env -i HOME=/home/relay PATH="$LAUNCHER_PATH" TERM=dumb codex --version > /dev/null 2>&1; echo $?)"
eq "cargo is there again" present "$(exists "$RUST/bin/cargo")"
eq "and nothing of the downloads" "absent absent" "$(exists "$NPM/lib/.from-lock") $(exists /var/tmp/relay-agent-vm-rust)"
# Ended between the mark and the removal: the two directories go, and nothing is installed again.
downloads_left
run leftover -t "$INSTALLS" || { bad "the role failed on the downloads of an ended run"; show leftover; }
eq "the downloads of an ended run are all that a further one removes" "2 absent absent" \
  "$(changed) $(exists "$NPM/lib/.from-lock") $(exists /var/tmp/relay-agent-vm-rust)"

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

# ---- plan D13: the image check fails on each thing the delta excludes ----
check_fails() { # $1 what, $2 the FAIL line's start
  /usr/local/sbin/relay-agent-vm-image-check > /tmp/check-d13.log 2>&1
  eq "image check with $1: exit 1" 1 $?
  grep -qF "FAIL  $2" /tmp/check-d13.log && ok "and it says: $2" || { bad "no line 'FAIL  $2'"; grep '^FAIL' /tmp/check-d13.log; }
}
# ---- the image contract: each part taken away and put back ----
without() { # $1 the path to move away, $2 the FAIL line's start
  mv "$1" "$1.keep"
  check_fails "no $1" "$2"
  mv "$1.keep" "$1"
}
without /usr/lib/systemd/system/relay-workspace-init.service "release file /usr/lib/systemd/system/relay-workspace-init.service: missing"
without /opt/relay/runtime/vm-guest-workspace-init.mjs "nothing beside the release in its directories below /opt: /opt/relay/runtime/vm-guest-workspace-init.mjs.keep"
without /opt/relay/bin/relay-turn "release link /opt/relay/bin/relay-turn: missing"
without /opt/relay/etc/hub-ca.pem "the hub's CA /opt/relay/etc/hub-ca.pem"
without /usr/sbin/wipefs "program /usr/sbin/wipefs"
without /usr/local/bin/pi "harness program pi"
without /usr/local/bin/fd "harness program fd"
without /home/relay/.npm-global/bin/codex "harness program codex"
chmod 0644 /opt/relay/runtime/relay-turn.mjs
check_fails "relay-turn.mjs not executable" "release file /opt/relay/runtime/relay-turn.mjs: it has mode 0644, not 0755"
chmod 0755 /opt/relay/runtime/relay-turn.mjs
ln -s /usr/lib/systemd/system/relay-workspace-init.service /etc/systemd/system/multi-user.target.wants/
check_fails "a unit enabled that asks for no enablement" "relay-workspace-init.service enabled in: nothing"
rm -f /etc/systemd/system/multi-user.target.wants/relay-workspace-init.service
without /usr/lib/systemd/system-preset/00-relay-guest.preset "first boot enables no unit nobody chose"
mkdir -p /etc/systemd/system-preset  # Ubuntu 24.04 has no such directory, and systemd reads one that is there
printf 'enable ssh.service\n' > /etc/systemd/system-preset/00-a.preset
check_fails "a preset that goes before the release's" "first boot enables no unit nobody chose"
rm -f /etc/systemd/system-preset/00-a.preset
chown relay /opt/relay/bin/relay-connector
check_fails "a program of the release that the relay user could change" "release file /opt/relay/bin/relay-connector: it belongs to 2000:0"
chown root /opt/relay/bin/relay-connector
cp /usr/lib/systemd/system/relay-connector.service /etc/systemd/system/
check_fails "a unit in the place of one of the release" "no file goes before one of the release: /etc/systemd/system/relay-connector.service"
rm -f /etc/systemd/system/relay-connector.service
mkdir -p /etc/systemd/system/relay-.service.d && : > /etc/systemd/system/relay-.service.d/x.conf
check_fails "a drop-in for the release's units" "the release's units have the image's drop-ins and no other"
rm -rf /etc/systemd/system/relay-.service.d
# A unit whose sandbox names a directory that only its own first command would make.
cp -p /usr/lib/systemd/system/relay-bootstrap.service /tmp/bootstrap.keep
sed -i 's|^\[Service\]$|&\nExecStartPre=+/usr/bin/install -d /run/relay/nowhere\nReadWritePaths=/run/relay/nowhere|' /usr/lib/systemd/system/relay-bootstrap.service
check_fails "a sandbox path that nothing makes" "relay-bootstrap.service: the paths of its sandbox are there before it starts: nothing makes /run/relay/nowhere"
cat /tmp/bootstrap.keep > /usr/lib/systemd/system/relay-bootstrap.service
# Ubuntu's own upgrades on again, one unit at a time.
for u in $OFF; do
  rm -f "/etc/systemd/system/$u"
  check_fails "$u on again" "unit $u is off: /usr/lib/systemd/system/$u is no link to /dev/null"
  ln -s /dev/null "/etc/systemd/system/$u"
done
# Units in an ordering cycle: the role itself refuses the image.
mkdir -p /etc/systemd/system/relay-bootstrap.path.d
printf '[Unit]\nBefore=sysinit.target\n' > /etc/systemd/system/relay-bootstrap.path.d/cycle.conf
run cycle -t relay_agent_vm_checks && bad "an image with an ordering cycle was accepted" || ok "an image with an ordering cycle is refused"
says cycle 'cannot be ordered' && ok "and it says why" || { bad "refused for another reason"; show cycle; }
rm -rf /etc/systemd/system/relay-bootstrap.path.d
# The cycle the relay repository's units once had.
cp -p /usr/lib/systemd/system/workspace.mount /tmp/mount.keep
sed -i -e '/^Options=/s/,nofail//' -e '/^Options=/s/nofail,//' /usr/lib/systemd/system/workspace.mount
grep -q '^Options=.*nofail' /usr/lib/systemd/system/workspace.mount && bad "nofail was not taken away"
run nofail -t relay_agent_vm_checks && bad "a workspace.mount without nofail was accepted" || ok "a workspace.mount without nofail is refused"
says nofail 'cannot be ordered' && ok "and it says why" || { bad "refused for another reason"; show nofail; }
cat /tmp/mount.keep > /usr/lib/systemd/system/workspace.mount
# Another `fd` before the package's on the launcher's PATH: the package is new enough, and what Pi would start is not.
for does in 'echo "fd 8.3.1"' 'echo "fd 9.0.0"; exit 1'; do
  rm -f /usr/local/bin/fd  # the link: written through, it would change the package's program
  printf '#!/bin/sh\n%s\n' "$does" > /usr/local/bin/fd && chmod 0755 /usr/local/bin/fd
  run fd -t relay_agent_vm_checks && bad "an fd was accepted that does: $does" || ok "an fd is refused that does: $does"
  says fd 'does not start, or is older than' && ok "and it says why" || { bad "refused for another reason"; show fd; }
done
ln -sfn /usr/bin/fdfind /usr/local/bin/fd
apt-get install -y -q --no-install-recommends cloud-init > /dev/null 2>&1
check_fails "cloud-init back" "no package cloud-init"
run healci -t relay_agent_vm_exclusions,relay_agent_vm_checks || { bad "the role did not purge cloud-init again"; show healci; }
eq "and the role purges it again" not-installed "$(pkg_state cloud-init)"
# What cloud-init makes for a login: without a key the role removes it (above); with one, or with somebody's file beside it, the role
# leaves it and the build fails.
LOGIN_TAGS=relay_agent_vm_exclusions,relay_agent_vm_checks
mkdir -p -m 0700 /root/.ssh && echo 'ssh-ed25519 AAAA stand-in' > /root/.ssh/authorized_keys
run rootkey -t "$LOGIN_TAGS" && bad "an image with a key for root was accepted" || ok "an image with a key for root is refused"
says rootkey 'no user key or credential file: /root/.ssh/authorized_keys' && ok "and it names the file" || { bad "refused for another reason"; show rootkey; }
eq "and the key is where it was" 1 "$(grep -c stand-in /root/.ssh/authorized_keys)"
printf '# no key\n\n' > /root/.ssh/authorized_keys
useradd -m -s /bin/bash ubuntu && mkdir -p /home/ubuntu/.ssh && cp /root/.ssh/authorized_keys /home/ubuntu/.ssh/ && : > /home/ubuntu/notes
run somebody -t "$LOGIN_TAGS" && bad "an image with a home in use was accepted" || ok "an image with a home in use is refused"
says somebody 'no user ubuntu' && ok "and it says why" || { bad "refused for another reason"; show somebody; }
eq "the file without a key is gone, and somebody's file is not" " present" "$(keyfiles) $(exists /home/ubuntu/notes)"
rm -f /home/ubuntu/notes
# A key and nothing beside it: a search of the home that passes over .ssh would find nothing, and the key would go with the user.
echo 'ssh-ed25519 AAAA stand-in' > /home/ubuntu/.ssh/authorized_keys
run userkey -t "$LOGIN_TAGS" && bad "an image with a key for ubuntu was accepted" || ok "an image with a key for ubuntu is refused"
says userkey 'no user ubuntu' && ok "and it says why" || { bad "refused for another reason"; show userkey; }
eq "and the key is where it was" 1 "$(grep -c stand-in /home/ubuntu/.ssh/authorized_keys)"
rm -f /home/ubuntu/.ssh/authorized_keys
run nologin -t "$LOGIN_TAGS" || { bad "the role did not remove the user again"; show nologin; }
eq "and the role removes the user again" " absent" "$(getent passwd ubuntu) $(exists /home/ubuntu)"
rmdir /root/.ssh
for c in bao cred; do
  printf '#!/bin/sh\n' > "/usr/local/bin/$c"
  check_fails "a $c command" "no command $c"
  rm -f "/usr/local/bin/$c"
done
mkdir -p /etc/openbao-agent
check_fails "an OpenBao agent's configuration directory" "no /etc/openbao-agent"
rmdir /etc/openbao-agent
cp -p /etc/fstab /tmp/fstab.keep 2> /dev/null || : > /tmp/fstab.keep
echo '/swap.img none swap sw 0 0' >> /etc/fstab
check_fails "a swap line in fstab" "no disk swap in /etc/fstab"
cat /tmp/fstab.keep > /etc/fstab
: > /swap.img
check_fails "a swap file" "no /swap.img"
rm -f /swap.img
cp -p /etc/systemd/zram-generator.conf /tmp/zram.keep
printf '[zram0]\nzram-size = min(ram / 2, 4096)\n' > /etc/systemd/zram-generator.conf
check_fails "zram capped at 4 GiB" 'zram swap of `ram / 2`'
cat /tmp/zram.keep > /etc/systemd/zram-generator.conf
echo 'network: {version: 2}' > /etc/netplan/50-cloud-init.yaml
check_fails "cloud-init's network file back" "no /etc/netplan/50-cloud-init.yaml"
rm -f /etc/netplan/50-cloud-init.yaml
/usr/local/sbin/relay-agent-vm-image-check > /tmp/check-ok2.log 2>&1
eq "image check after all of that is undone: exit 0" 0 $?
run third || { bad "third apply failed"; show third; }
eq "and a further apply changes nothing" 0 "$(changed)"

# ---- with a cache disk, and back: by label, enabled, never formatted or mounted here ----
CACHE_TAGS=relay_agent_vm_cache,relay_agent_vm_docker,relay_agent_vm_checks
run cachedisk -t "$CACHE_TAGS" -e relay_agent_vm_cache_disk=true || { bad "apply with a cache disk failed"; show cachedisk; }
eq "the cache mount unit: label and mount point" "What=/dev/disk/by-label/relay-cache Where=/cache" \
  "$(grep -E '^(What|Where)=' /etc/systemd/system/cache.mount 2> /dev/null | tr '\n' ' ' | sed 's/ $//')"
eq "the cache mount is enabled" present "$(exists /etc/systemd/system/multi-user.target.wants/cache.mount)"
eq "docker.service waits for the cache mount and for nothing else of the role's" "10-relay-cache.conf RequiresMountsFor=/cache" \
  "$(ls /etc/systemd/system/docker.service.d 2> /dev/null | tr '\n' ' ')$(grep -h '^RequiresMountsFor=' /etc/systemd/system/docker.service.d/*.conf 2> /dev/null | tr '\n' ' ' | sed 's/ $//')"
grep -q 'relay-agent-vm-image-check: [0-9]* checks, 0 failed' /tmp/run-cachedisk.log && ok "the image check reports 0 failed with a cache disk" || { bad "no '0 failed' with a cache disk"; show cachedisk; }
run nocachedisk -t "$CACHE_TAGS" || { bad "apply without the cache disk again failed"; show nocachedisk; }
no_cache_disk "the cache disk taken away"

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

# ---- LAST: this container is the image that ../test-boot-docker.sh boots ----
rm -f /etc/relay-agent-vm-boot-chain
if [ "$RELEASE" = /relay ]; then : > /etc/relay-agent-vm-boot-chain; fi

[ "$fail" -eq 0 ] && echo "relay_agent_vm converge: all cases passed" || echo "relay_agent_vm converge: FAILURES"
exit "$fail"
