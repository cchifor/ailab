output "build_vm" {
  description = "The build VM the image-build Job starts, verifies and converts to the template."
  value = {
    node    = proxmox_virtual_environment_vm.build.node_name
    vmid    = proxmox_virtual_environment_vm.build.vm_id
    pool    = var.build_pool_id
    vnet    = data.proxmox_sdn_vnet.agent.id
    seed    = local.seed_file_id
    storage = var.vm_datastore_id
  }
}

output "image_inputs_sha256" {
  description = "SHA-256 over image_sha256, source_commit, seed_version and, unless it is `none`, apt_snapshot. The build VM's description carries it as `relay-image-inputs=<hex>` until the Job writes the image digest."
  value       = local.image_inputs
}

output "cloud_image_file_id" {
  description = "The imported cloud image, as a Proxmox volume id."
  value       = proxmox_download_file.ubuntu_cloud.id
}
