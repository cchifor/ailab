#!/usr/bin/env bash
# Converge the relay_agent_vm role in a plain Ubuntu 24.04 container (the cases are in converge/converge.sh), then
# boot what came out of it (test-boot-docker.sh). Before that, in a container of its own, the upgrade to one state of Ubuntu's
# archives (converge/apt-snapshot.sh; APT_SNAPSHOT names the state, otherwise it is that of two hours ago).
#
#   bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
#   RELAY_GUEST_RELEASE=<what `relay_agent_guest_units.py unpack` made> bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
#   PLAYWRIGHT_VERSION=<x.y.z> bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
#
# The converge container is NOT privileged and has no systemd as PID 1: the role starts nothing, it only installs and
# enables. It needs the network (converge.sh lists the hosts) and no credential. It runs on the machine that
# has Docker and touches no host of the estate. Takes several minutes: it installs the whole image.
# UBUNTU_IMAGE: pin a digest where the run must be repeatable (CI).
# ANSIBLE_CORE=<x.y.z>: another ansible-core than Ubuntu's own package, which is what the build VM installs.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
UBUNTU_IMAGE="${UBUNTU_IMAGE:-ubuntu:24.04}"

hostpath() { if command -v cygpath > /dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

mounts=(-v "$(hostpath "$ROOT"):/repo:ro" -v "$(hostpath "$HERE/converge"):/t:ro")
if [ -n "${RELAY_GUEST_RELEASE:-}" ]; then
  [ -f "$RELAY_GUEST_RELEASE/release.json" ] || { echo "RELAY_GUEST_RELEASE=$RELAY_GUEST_RELEASE has no release.json"; exit 2; }
  mounts+=(-v "$(hostpath "$(cd "$RELAY_GUEST_RELEASE" && pwd)"):/relay:ro")
fi

name="${CONTAINER_PREFIX:-relay-agent-vm}-converge-$$"
export MSYS_NO_PATHCONV=1
trap 'docker rm -f "$name" "$name-apt" > /dev/null 2>&1 || true; docker rmi -f "$name" > /dev/null 2>&1 || true' EXIT
docker run --rm --name "$name-apt" "${mounts[@]}" -e "APT_SNAPSHOT=${APT_SNAPSHOT:-}" "$UBUNTU_IMAGE" bash /t/apt-snapshot.sh
docker run --name "$name" "${mounts[@]}" \
  -e "PLAYWRIGHT_VERSION=${PLAYWRIGHT_VERSION:-}" -e "ANSIBLE_CORE=${ANSIBLE_CORE:-}" \
  "$UBUNTU_IMAGE" bash /t/converge.sh
docker commit "$name" "$name" > /dev/null
docker rm -f "$name" > /dev/null
bash "$HERE/test-boot-docker.sh" "$name"
