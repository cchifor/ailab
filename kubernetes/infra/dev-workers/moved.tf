# Renames of 2026-12-28 (owner decision): the three VMs created on 2026-12-27 take new names. The vmids,
# disks and addresses stay; only the map key (the state address) and the VM name change.
#   dev-worker-7 (vmid 4207, .45) -> dev-worker-5
#   dev-worker-8 (vmid 4208, .46) -> dev-worker-6
#   operator-1   (vmid 4210, .13) -> dev-operator
# Without these blocks a map-key edit plans a destroy and a create of each VM. With them the plan moves
# each state entry and updates `name` in place; no VM is replaced. Expect exactly that per VM in the
# targeted saved plan, plus the known read-back lines (docs/runbooks/dev-workers.md "State and known
# plan lines").
#
# The guest does not take the new name from this apply: `initialization` is in ignore_changes, and
# cloud-init reads the hostname from the VM name only when Proxmox regenerates the cloud-init drive.
# After the apply, per VM: `qm cloudinit update <vmid>`, then a reboot. The new cloud-init instance-id
# makes the next boot set the hostname AND regenerate the SSH host keys: confirm the MAC out of band and
# re-pin known_hosts (docs/runbooks/dev-workers.md "IP renumber").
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
