output "dev_worker_vms" {
  description = "Dev-worker and operator VMs (name => host node / vmid / IP / role)."
  value = {
    for k, v in local.dev_worker_nodes : k => { # the effective ip (lab-vlan.tf)
      node = v.node_name
      vmid = v.vm_id
      ip   = v.ip
      role = v.role
    }
  }
}
