#!/bin/bash
# One state of Ubuntu's archives (tasks/apt_snapshot.yml), with real apt and the real archive. Runs INSIDE a container of its own (a plain
# ubuntu:24.04, root, no systemd as PID 1, not privileged), started by ../test-converge-docker.sh, which mounts the repository at /repo and
# this directory at /t. Exit 1 if any case fails. A few minutes.
#
# NEEDS THE NETWORK: Ubuntu's archive, snapshot.ubuntu.com, github.com release downloads. No credential.
#
# What it shows: when the snapshot archive cannot be reached the role stops, and it takes nothing from the archives of the day although
# their lists are there; it stops too when apt was not told of the state, or of another one, or of one while the site asks for none; with
# the state it upgrades what is behind it, installs from it and leaves the kernel as it is; a second run changes nothing; neither the
# setting nor a hold is left; what another source lists is no finding; and a phased version above a security update leaves no package behind.
# What it cannot show: the serial of the disk and cloud-init's `bootcmd`, which bring the state into the build VM. That is the build in a
# virtual machine (../build-vm).
set -u
export DEBIAN_FRONTEND=noninteractive ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=False ANSIBLE_ROLES_PATH=/repo/ansible/roles
export ANSIBLE_STDOUT_CALLBACK=default ANSIBLE_CALLBACK_RESULT_FORMAT=yaml

# A state that is over, and hardly older than what is installed below before apt is told of it.
STATE="${APT_SNAPSHOT:-$(date -u -d '2 hours ago' +%Y%m%dT%H%M%SZ)}"
OTHER=20260901T000000Z
SETTING=/etc/apt/apt.conf.d/50relay-agent-vm-build
# The kernel of Ubuntu 24.04 on its first day. Every state has a newer one.
KERNEL=6.8.0-31

fail=0
ok() { echo "PASS: $*"; }
bad() {
  echo "FAIL: $*"
  fail=1
}
eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: expected '$2', got '$3'"; fi; }
run() { # $1 label, then ansible-playbook args; leaves the PLAY RECAP line in RECAP
  local label=$1 rc
  shift
  ansible-playbook -i localhost, /t/play.yml -e @/t/vars.yml -e @/tmp/release.yml -t relay_agent_vm_packages "$@" > "/tmp/run-$label.log" 2>&1
  rc=$?
  RECAP=$(grep -E '^localhost +:' "/tmp/run-$label.log" | tail -1)
  echo "== $label: rc=$rc  $RECAP"
  return $rc
}
says() { tr -s '\n ' ' ' < "/tmp/run-$1.log" | grep -qF "$2"; }
stops() { # $1 label, $2 what it has to say, then the arguments of the run
  local label=$1 word=$2
  shift 2
  if run "$label" "$@"; then bad "the role went on ($label)"; else ok "the role stops ($label)"; fi
  says "$label" "$word" && ok "and it says why" || { bad "stopped for another reason"; tail -40 "/tmp/run-$label.log"; }
  eq "and no package was changed" "$BEFORE" "$(packages)"
}
packages() { dpkg-query -W -f '${Package} ${Version} ${Architecture}\n' | sort | sha256sum | cut -d' ' -f1; }
version() { dpkg-query -W -f '${Version}' "$1" 2> /dev/null || echo none; }
# As the build VM's seed writes it (roles/relay_agent_vm_build_seed/templates/user-data.yaml.j2).
tell_apt() {
  printf '%s "%s";\n' APT::Snapshot "$1" APT::Get::Never-Include-Phased-Updates true APT::Update::Error-Mode any > "$SETTING"
}

apt-get update -q > /dev/null && apt-get install -y -q --no-install-recommends ca-certificates python3 python3-yaml python3-apt systemd \
  ansible-core "linux-image-virtual=$KERNEL.31" "linux-image-$KERNEL-generic" > /tmp/seed.log 2>&1 \
  || { echo "seed install failed"; tail -20 /tmp/seed.log; exit 1; }
# A made-up relay release: the role asks for one on every run, and installs nothing of it here.
rm -rf /work && mkdir -p /work && cp -r /repo/ansible /repo/scripts /work/
digest=$(python3 /work/scripts/tests/relay_guest_release.py /tmp/fetched) \
  && sed -i "s/^  relay_artifact: .*/  relay_artifact: $digest/" /work/ansible/relay-agent-vm-image-inputs.yml \
  && python3 /work/scripts/relay_agent_guest_units.py render --artifact /tmp/fetched \
  && python3 /work/scripts/relay_agent_guest_units.py unpack --from /tmp/fetched/rootfs.tar --into /tmp/release \
  || { echo "the made-up release could not be unpacked"; exit 1; }
echo "relay_agent_vm_release_dir: /tmp/release" > /tmp/release.yml
BEFORE=$(packages)
echo "note: the state $STATE; $(apt-get -s upgrade 2> /dev/null | grep -c '^Inst ') packages behind today's archives, without a second kernel"

# ---- the archive is not there: nothing else takes its place ----
hosts=$(cat /etc/hosts)
echo "127.0.0.1 snapshot.ubuntu.com" >> /etc/hosts
tell_apt "$STATE"
stops unreachable "Failed to update apt cache" -e "relay_agent_vm_apt_snapshot=$STATE"
printf '%s\n' "$hosts" > /etc/hosts

# ---- apt and the site do not agree ----
rm -f "$SETTING"
stops untold "apt has lists that are not of the state $STATE" -e "relay_agent_vm_apt_snapshot=$STATE"
tell_apt "$STATE"
stops another "apt has lists that are not of the state $OTHER" -e "relay_agent_vm_apt_snapshot=$OTHER"
tell_apt "$STATE"
stops form "relay_agent_vm_apt_snapshot must be" -e "relay_agent_vm_apt_snapshot=2026-12-24"
# An earlier boot of the machine had a state and this one has none: with what that boot left, with the same words in another file, and with
# a source that names the state itself.
stops leftover "but apt goes by a state of the archives" -e relay_agent_vm_apt_snapshot=none
mv "$SETTING" /etc/apt/apt.conf.d/99other
stops elsewhere "$SETTING is not there" -e relay_agent_vm_apt_snapshot=none
rm -f /etc/apt/apt.conf.d/99other
printf 'Types: deb\nURIs: http://archive.ubuntu.com/ubuntu\nSuites: noble\nComponents: main\nSnapshot: %s\n' "$STATE" > /etc/apt/sources.list.d/other.sources
stops source "/etc/apt/sources.list.d/other.sources" -e relay_agent_vm_apt_snapshot=none
rm -f /etc/apt/sources.list.d/other.sources

# ---- the state ----
tell_apt "$STATE"
started=$SECONDS
run state -e "relay_agent_vm_apt_snapshot=$STATE" && ok "the role goes to the state" || { bad "the role stopped"; tail -60 /tmp/run-state.log; }
echo "note: it took $((SECONDS - started)) seconds, with the base packages"
eq "the setting is gone" absent "$([ -e "$SETTING" ] && echo present || echo absent)"
eq "the kernel is the one from before" "$KERNEL.31" "$(version linux-image-virtual)"
eq "and it is the only one" "/boot/vmlinuz-$KERNEL-generic" "$(ls /boot/vmlinuz-* | paste -sd' ')"
eq "nothing is held" "" "$(apt-mark showhold)"
eq "a package that the role installs is there" yes "$([ "$(version qemu-guest-agent)" != none ] && echo yes)"
left=$(tell_apt "$STATE" && apt-get update -q > /dev/null 2>&1 && apt-get -s upgrade 2> /dev/null | sed -nE 's/^Inst ([^ ]+) .*/\1/p' | paste -sd' ')
eq "and nothing but the kernel is behind that state" "" "$(tr ' ' '\n' <<< "$left" | grep -v '^linux-' | paste -sd' ')"
again=$(packages)
run second -e "relay_agent_vm_apt_snapshot=$STATE" || { bad "the second run stopped"; tail -40 /tmp/run-second.log; }
eq "a second run changes no package" "$again" "$(packages)"
eq "and nothing else but the setting that was put back for it" 0 "$(sed -nE 's/.*changed=([0-9]+).*/\1/p' <<< "$RECAP")"

after() { python3 /repo/ansible/roles/relay_agent_vm/files/relay-agent-vm-apt-snapshot.py after "$1" 2>&1; }

# ---- another source, which goes by no state of Ubuntu's ----
# A made-up one, with two versions of a package that Ubuntu lists older. The first is installed, and the second waits there.
OTHERS=/tmp/others
mkdir -p "$OTHERS/hello/DEBIAN"
for number in 98 99; do
  printf 'Package: hello\nVersion: %s\nArchitecture: %s\nMaintainer: Nobody <nobody@example.invalid>\nDescription: made up\n' \
    "$number" "$(dpkg --print-architecture)" > "$OTHERS/hello/DEBIAN/control"
  dpkg-deb -b "$OTHERS/hello" "$OTHERS/hello_$number.deb" > /dev/null
  dpkg-deb -f "$OTHERS/hello_$number.deb" >> "$OTHERS/Packages"
  printf 'Filename: ./hello_%s.deb\nSize: %s\nSHA256: %s\n\n' "$number" "$(stat -c %s "$OTHERS/hello_$number.deb")" \
    "$(sha256sum "$OTHERS/hello_$number.deb" | cut -d' ' -f1)" >> "$OTHERS/Packages"
done
printf 'Origin: Others\nSuite: others\nDate: %s\nSHA256:\n %s %s Packages\n' "$(LC_ALL=C date -u '+%a, %d %b %Y %H:%M:%S UTC')" \
  "$(sha256sum "$OTHERS/Packages" | cut -d' ' -f1)" "$(stat -c %s "$OTHERS/Packages")" > "$OTHERS/Release"
echo "deb [trusted=yes] file:$OTHERS ./" > /etc/apt/sources.list.d/others.list
tell_apt "$STATE"
apt-get update -q > /tmp/others.log 2>&1 && apt-get install -y -q hello=98 >> /tmp/others.log 2>&1 \
  || { bad "the package of the other source does not install"; tail -20 /tmp/others.log; }
eq "a newer version waits in the other source" 99 "$(apt-cache policy hello | sed -nE 's/^ +Candidate: //p')"
eq "Ubuntu lists it too" yes "$(apt-cache madison hello | grep -q 'snapshot.ubuntu.com' && echo yes)"
eq "and what the other source lists is no finding" "" "$(after "$STATE")"
rm -f /etc/apt/sources.list.d/others.list
apt-get update -q >> /tmp/others.log 2>&1 || { bad "no lists without the other source"; tail -20 /tmp/others.log; }
said=$(after "$STATE")
if [[ "$said" == *"newer than the state $STATE"*": hello" ]]; then ok "a version that no list has is newer than the state"; else bad "passed over: $said"; fi
apt-get purge -y -q hello >> /tmp/others.log 2>&1

# ---- a phased version above a security update ----
# On this day sqlite had one: 2.11 in noble-updates for 10 percent of the machines, and 2.8 in noble-security. Ubuntu keeps a state for two
# years at least. The other packages here are of a later day, so the program finds something in any case: what it finds first is what counts.
HIDDEN=20261125T000000Z SQLITE=3.45.1-1ubuntu2
tell_apt "$HIDDEN"
apt-mark hold linux-image-virtual > /dev/null
apt-get update -q > /tmp/hidden.log 2>&1 && apt-get install -y -q --allow-downgrades "libsqlite3-0=$SQLITE" >> /tmp/hidden.log 2>&1 \
  || { bad "sqlite of the first day does not install"; tail -20 /tmp/hidden.log; }
said=$(after "$HIDDEN")
if [[ "$said" == *"left packages behind"*libsqlite3-0* ]]; then ok "a package under a phased version is behind"; else bad "passed over: $said"; fi
apt-get upgrade -y -q --with-new-pkgs >> /tmp/hidden.log 2>&1 || { bad "the upgrade failed"; tail -20 /tmp/hidden.log; }
eq "apt's upgrade takes the phased version then" "$SQLITE.11" "$(version libsqlite3-0)"
said=$(after "$HIDDEN")
if [[ "$said" == *"left packages behind"* ]]; then bad "still behind: $said"; else ok "and the package is behind no longer"; fi

[ "$fail" -eq 0 ] && echo "ALL PASSED" || echo "FAILED"
exit "$fail"
