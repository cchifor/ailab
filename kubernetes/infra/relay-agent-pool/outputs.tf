output "template" {
  description = "The verified template this workspace clones from."
  value = {
    node         = var.node_name
    vmid         = data.proxmox_vm.template.id
    image_digest = var.image_digest
  }
}

output "test_vm" {
  description = "The R0/R1 test VM, or null while test_vm_enabled is false. The probe Job and the gate Job read it."
  value = var.test_vm_enabled ? {
    node = proxmox_virtual_environment_vm.test[0].node_name
    vmid = proxmox_virtual_environment_vm.test[0].vm_id
    pool = var.pool_id
  } : null
}
