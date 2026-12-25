#!/usr/bin/env bash
# Converge the relay_agent_vm role in a plain Ubuntu 24.04 container. The cases are in converge/converge.sh.
#
#   bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
#   RELAY_GUEST_UNITS=/path/to/relay/deploy/vm-guest bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
#   PLAYWRIGHT_VERSION=<x.y.z> bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
#
# The container is NOT privileged and has no systemd as PID 1: the role starts nothing, it only installs and
# enables. It needs the network (converge.sh lists the hosts) and no credential. It runs on the machine that
# has Docker and touches no host of the estate. Takes several minutes: it installs the whole image.
# UBUNTU_IMAGE: pin a digest where the run must be repeatable (CI).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
UBUNTU_IMAGE="${UBUNTU_IMAGE:-ubuntu:24.04}"

hostpath() { if command -v cygpath > /dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

mounts=(-v "$(hostpath "$ROOT"):/repo:ro" -v "$(hostpath "$HERE/converge"):/t:ro")
if [ -n "${RELAY_GUEST_UNITS:-}" ]; then
  [ -f "$RELAY_GUEST_UNITS/workspace.mount" ] || { echo "RELAY_GUEST_UNITS=$RELAY_GUEST_UNITS has no workspace.mount"; exit 2; }
  mounts+=(-v "$(hostpath "$RELAY_GUEST_UNITS"):/guest-units:ro")
fi

MSYS_NO_PATHCONV=1 docker run --rm "${mounts[@]}" \
  -e "PLAYWRIGHT_VERSION=${PLAYWRIGHT_VERSION:-}" -e "ANSIBLE_CORE=${ANSIBLE_CORE:-2.20.0}" \
  "$UBUNTU_IMAGE" bash /t/converge.sh
