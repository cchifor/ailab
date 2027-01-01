#!/usr/bin/env bash
# The FIRST BOOT of a converged image, under a real systemd in a container. The cases are in boot/boot.sh.
#
#   bash ansible/roles/relay_agent_vm/tests/test-boot-docker.sh <image: the converged container, committed>
#
# test-converge-docker.sh runs it on what it built. The container has no network and is NOT privileged; it has
# CAP_SYS_ADMIN and no AppArmor profile, because systemd as PID 1 mounts, and each unit's sandbox is made of mounts.
# What it cannot show: the boot of the image's own kernel, the workspace disk, an address from DHCP, and the real
# programs against a hub. Those are the first live VM's.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${1:?the image to boot}"
name="${CONTAINER_PREFIX:-relay-agent-vm}-boot-$$"
hostpath() { if command -v cygpath > /dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }
export MSYS_NO_PATHCONV=1
trap 'docker rm -f "$name" > /dev/null 2>&1 || true' EXIT

# -t: the units that talk to the console get one, as in a VM.
docker run -d -t --name "$name" --network none --cap-add SYS_ADMIN --security-opt apparmor=unconfined \
  --cgroupns private --tmpfs /run --tmpfs /run/lock --stop-signal SIGRTMIN+3 \
  -v "$(hostpath "$HERE/boot"):/t:ro" "$IMAGE" \
  bash -c 'bash /t/seal.sh && mount -o remount,rw /sys/fs/cgroup && exec /sbin/init' > /dev/null
docker exec "$name" bash /t/boot.sh || {
  rc=$?
  echo "== the container's console"
  docker logs --tail 40 "$name" 2>&1 | tr -d '\033' || true
  exit "$rc"
}
