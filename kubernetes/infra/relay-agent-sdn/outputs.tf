output "agent_vnets" {
  description = "Per host that has a VNet: the zone, the VNet (also the bridge name on the host), the /24 and the gateway. S18b puts the template's NIC on `vnet`; S20c names `zone` and `vnet` in host_vars; D7's verifier takes one VNet per node."
  value = {
    for node, row in local.hosts : node => {
      zone    = proxmox_sdn_zone_simple.agent[node].id
      vnet    = proxmox_sdn_vnet.agent[node].id
      cidr    = proxmox_sdn_subnet.agent[node].cidr
      gateway = proxmox_sdn_subnet.agent[node].gateway
    }
  }
}

output "sdn_use_acl_paths" {
  description = "The ACL path of each agent VNet. The provider token gets SDN.Use on each of these, with no propagation, and on nothing else under /sdn (S19, D12). This module grants nothing."
  value = {
    for node, row in local.hosts : node =>
    "/sdn/zones/${proxmox_sdn_zone_simple.agent[node].id}/${proxmox_sdn_vnet.agent[node].id}"
  }
}

output "zones_pending" {
  description = "Per zone, whether Proxmox still reports configuration that has not been applied, as read at the last refresh. Every value must be false after an apply; the runbook says what to do if one is true."
  value       = { for node, zone in proxmox_sdn_zone_simple.agent : node => zone.pending }
}
