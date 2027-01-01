#!/bin/bash
# What cloud-init leaves on the build VM at its first boot, made in the converge container by cloud-init itself. Started by
# converge.sh, as root, after openssh-server and cloud-init are installed; the repository is at /repo.
#
# It runs cloud-init's init stage with the build VM's own user-data (the template of the role relay_agent_vm_build_seed).
# That stage writes the network file, the default user with its sudo rule, and an authorized_keys for that user and for root.
# The user-data's packages and commands belong to a later stage, which does not run here: no build is started.
# converge.sh says what must be there afterwards. This script's exit code says only that cloud-init was started.
set -euo pipefail

SEED=/var/lib/cloud/seed/nocloud
LOG=/tmp/first-boot.log
: > "$LOG"

# The container image has a user `ubuntu` of its own. The cloud image has none until cloud-init makes it.
if getent passwd ubuntu > /dev/null; then userdel -r ubuntu >> "$LOG" 2>&1; fi

mkdir -p "$SEED"
printf 'instance-id: relay-agent-vm-build\n' > "$SEED/meta-data"
python3 -B /repo/ansible/roles/relay_agent_vm/tests/render-seed.py --url https://mirror.example.invalid/ailab.git \
  --commit 0123456789abcdef0123456789abcdef01234567 --into "$SEED/user-data"

# A container lets nobody set its hostname, and cloud-init's exit code counts that. What it made is looked at instead.
cloud-init init --local >> "$LOG" 2>&1 || echo "cloud-init init --local: exit $?" >> "$LOG"
cloud-init init >> "$LOG" 2>&1 || echo "cloud-init init: exit $?" >> "$LOG"

# cloud-init lets netplan make units for the network, below /run/systemd/system. By that directory systemctl and the packages' own
# scripts tell whether systemd runs: on the build VM it does. Here it does not, and with the directory `systemctl enable` and
# an upgrade of libc6 fail, because nothing answers them.
rm -rf /run/systemd/system
