output "relay_agent_egress_sha256" {
  description = "The canonical hash of the relay-agent-egress group and the agent-public-v4 IP set (D14 pins it). Compare with `relay_agent_firewall.py hash --cluster-fw /etc/pve/firewall/cluster.fw` on a host."
  value       = var.relay_agent_egress_sha256
}

output "security_group" {
  description = "The group the agent VM template attaches by name (S18b)."
  value       = proxmox_virtual_environment_cluster_firewall_security_group.agent_egress.name
}

output "datacenter_enable" {
  description = "The datacenter firewall switch this module wrote. False in S21b."
  value       = proxmox_virtual_environment_cluster_firewall.datacenter.enabled
}
