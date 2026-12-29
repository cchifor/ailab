output "runner_vms" {
  description = "GitHub Actions runner VMs (name => host node / vmid / IP)."
  value = {
    for k, v in local.runner_nodes : k => { # the effective ip (lab-vlan.tf)
      node = v.node_name
      vmid = v.vm_id
      ip   = v.ip
    }
  }
}
