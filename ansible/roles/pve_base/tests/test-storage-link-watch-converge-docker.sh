#!/usr/bin/env bash
# Converge the pve_base storage_link_watch tasks in a Docker container with systemd as PID 1 (tasks_from, so the rest
# of pve_base is not involved), then run the detector's unit under its own hardening against a real interface: a veth
# pair whose far end, in a network namespace, plays the NAS. `tc netem loss 100%` on the near end drops every packet
# before the driver counts it, while the far end keeps sending: the 2026-12-12 TX-wedge signature (link up, carrier,
# tx_packets flat, rx_packets growing). Cases are in storage-link-watch-converge/converge.sh: a first --check; apply;
# idempotence and --check after apply; a healthy link; the wedge and its recovery; the role off (storage_role eth)
# and a second time off.
#
#   bash ansible/roles/pve_base/tests/test-storage-link-watch-converge-docker.sh
#
# MANUAL, not in CI: the image build needs the network (Debian, PyPI). --privileged is for systemd as PID 1, the
# network namespace and tc; it applies to the Docker host's VM or kernel, never to a lab host, and the container has
# its own network namespace (the veth pair lives in it). On Windows use Git Bash with Docker Desktop.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
IMAGE=pve-storage-link-watch-converge:local
NAME="pve-storage-link-watch-converge-$$"

cleanup() { docker rm -f "$NAME" > /dev/null 2>&1 || true; }
trap cleanup EXIT

hostpath() { if command -v cygpath > /dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

docker build -q -t "$IMAGE" "$(hostpath "$HERE/storage-link-watch-converge")"
MSYS_NO_PATHCONV=1 docker run -d --name "$NAME" --privileged --cgroupns=host \
  -v /sys/fs/cgroup:/sys/fs/cgroup:rw --tmpfs /run --tmpfs /run/lock \
  -v "$(hostpath "$ROOT"):/repo:ro" -v "$(hostpath "$HERE/storage-link-watch-converge"):/t:ro" "$IMAGE" > /dev/null
for _ in $(seq 1 30); do
  case "$(docker exec "$NAME" systemctl is-system-running 2> /dev/null || true)" in
    running | degraded) break ;;
  esac
  sleep 1
done
MSYS_NO_PATHCONV=1 docker exec "$NAME" bash /t/converge.sh
