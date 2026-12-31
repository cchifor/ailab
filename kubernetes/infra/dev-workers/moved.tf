# Renames of 2026-12-28 (owner decision): the three VMs created on 2026-12-27 take new names. The vmids,
# disks and addresses stay; only the map key (the state address) and the VM name change.
#   dev-worker-7 (vmid 4207, .45) -> dev-worker-5
#   dev-worker-8 (vmid 4208, .46) -> dev-worker-6
#   operator-1   (vmid 4210, .13) -> dev-operator
# Without these blocks a map-key edit plans a destroy and a create of each VM. With them the plan moves
# each state entry and updates `name` in place; no VM is replaced. proxmox_virtual_environment_vm.dev_worker
# is the module's only resource keyed by dev_worker_nodes (the image download has no for_each), so these
# three blocks are all the rename needs.
#
# ONE saved plan targets all three new addresses: a moved instance that a -target leaves out is an error
# ("Moved resource instances excluded by targeting"). Apply it only if it shows exactly 3 moves, 0 to add,
# 0 to destroy, and in-place updates of these three VMs: `name`, plus the known read-back lines
# (docs/runbooks/dev-workers.md "State and known plan lines"). Anything else: stop.
#
# The guest does not take the new name from the apply itself: `initialization` is in ignore_changes, and
# cloud-init reads the hostname from the VM name when Proxmox regenerates the cloud-init drive, which it
# also does at EVERY cold start (qm start, a stop and start, a host reboot), not only at
# `qm cloudinit update`. So from the apply on, the next cold start of 4207, 4208 or 4210, for whatever
# reason, gives the guest a new instance-id: cloud-init sets the new hostname, regenerates the SSH host keys
# and re-runs its per-instance modules. Do not leave that to chance: straight after the apply, one VM at a
# time, `qm cloudinit update <vmid>` and a reboot, then confirm the MAC out of band and re-pin known_hosts
# (docs/runbooks/dev-workers.md "IP renumber" and "Renaming a VM"). dev-operator last: it holds the backup
# copy of this state, so re-sync that copy first and check its serial and sha256 after the reboot.
#
# Keep these blocks until every state copy (dev-worker-4's and dev-operator's backup) has been applied
# past them; removing them earlier would plan the destroy and create again.

moved {
  from = proxmox_virtual_environment_vm.dev_worker["dev-worker-7"]
  to   = proxmox_virtual_environment_vm.dev_worker["dev-worker-5"]
}

moved {
  from = proxmox_virtual_environment_vm.dev_worker["dev-worker-8"]
  to   = proxmox_virtual_environment_vm.dev_worker["dev-worker-6"]
}

moved {
  from = proxmox_virtual_environment_vm.dev_worker["operator-1"]
  to   = proxmox_virtual_environment_vm.dev_worker["dev-operator"]
}
