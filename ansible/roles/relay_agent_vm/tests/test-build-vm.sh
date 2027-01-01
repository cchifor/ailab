#!/usr/bin/env bash
# The whole image build in a virtual machine that is thrown away, and the first start of what it made. What is real in it
# and what is not: build-vm/trial.py and docs/runbooks/relay-agent-vm-image.md, "The build in a virtual machine".
#
#   RELAY_GUEST_ROOTFS=<the rootfs.tar that `relay_agent_guest_units.py fetch` wrote> bash ansible/roles/relay_agent_vm/tests/test-build-vm.sh
#
# It tests the commit that is checked out, not what is changed beside it. QEMU runs in a container that gets /dev/kvm and
# nothing else of the machine: no directory, no socket, no network of the host, no capability. The commit and the release
# are copied into it. It needs the network (cloud-images.ubuntu.com, what converge/converge.sh lists, and snapshot.ubuntu.com
# when `apt_snapshot` of the commit's site.yaml names a time) and no credential, and it publishes nothing. About ten minutes,
# 7 GiB of memory, and up to 20 GB of disk while it runs.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
ROOTFS="${RELAY_GUEST_ROOTFS:?the rootfs.tar of the pinned relay release}"
[ -f "$ROOTFS" ] || { echo "RELAY_GUEST_ROOTFS=$ROOTFS is not there"; exit 2; }
[ -c /dev/kvm ] || { echo "this machine has no /dev/kvm: nothing was tested. The check needs a machine that has it."; exit 1; }

# One name for the container and its image, and no process id in it: what a killed run left is removed by the next one. So one
# run at a time on a machine. The workflow keeps to it: `concurrency` in .gitea/workflows/relay-agent-vm-build-trial.yaml is
# one group for every branch, and a second run waits.
name="${CONTAINER_PREFIX:-relay-agent-vm}-build"
remove() { docker rm -f "$name" > /dev/null 2>&1 || true; docker rmi -f "$name" > /dev/null 2>&1 || true; }
remove
work="$(mktemp -d)"
trap 'remove; rm -rf "$work"' EXIT

commit="$(git -C "$ROOT" rev-parse HEAD)"
# `docker cp` keeps owner and mode, and root without capabilities reads only what everybody may read.
umask 022
install -m 0644 "$ROOTFS" "$work/rootfs.tar"
# A copy without the checkout's own settings, in which a job may keep a credential.
git clone -q --bare "$ROOT" "$work/repo.git"
docker build -q -t "$name" "$HERE/build-vm" > /dev/null
docker create --rm --name "$name" --device /dev/kvm --cap-drop ALL --security-opt no-new-privileges \
  --memory 7g --memory-swap 7g --cpus 4 --pids-limit 1024 -e "COMMIT=$commit" "$name" > /dev/null
docker cp "$work/repo.git" "$name:/in/repo.git" > /dev/null
docker cp "$work/rootfs.tar" "$name:/in/rootfs.tar" > /dev/null
docker start -a "$name" &
client=$!
# The container ends itself a minute after the last of these, and `--rm` removes it: also when this script was killed.
while kill -0 "$client" 2> /dev/null; do
  docker exec "$name" touch /trial/alive > /dev/null 2>&1 || true
  sleep 5
done
wait "$client"
