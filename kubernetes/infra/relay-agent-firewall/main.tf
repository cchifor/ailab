# The Proxmox firewall as code, DISABLED, and the Relay agent VM security group.
#
# DRAFT for review. Stage S21b of the VM-per-agent provider plan (relay repository,
# docs/plans/2026-12-25-vm-provider/plan.md, sections A5 and B). Runbook: docs/runbooks/relay-agent-vm-firewall.md.
# Nothing here has been planned or applied. The operator applies it, with the datacenter `enable` at 0.
#
# What this module writes, all of it through the API:
#   /etc/pve/firewall/cluster.fw        [OPTIONS] enable 0 and three ACCEPT policies; five IP sets; the host
#                                       accepts; the relay-agent-egress group
#   /etc/pve/nodes/<node>/host.fw       [OPTIONS] nf_conntrack_allow_invalid 1, nftables 0
#
# What it does not do:
#   - turn the firewall on (S21c, in an owner-approved window, under a local dead-man timer);
#   - set a host policy to DROP (S21d, one host at a time);
#   - touch a guest: no NIC flag, no VM-level firewall file. The template carries those (S18b);
#   - write the forward rules for agent traffic. A forward policy exists only on the nftables backend, so the
#     host outer filter of S20e carries them.
#
# Every value comes from generated/firewall.tfvars.json (variables.tf says why). Order: the IP sets first,
# because rules name them; the datacenter options last, because they carry the switch.

resource "proxmox_virtual_environment_firewall_ipset" "cluster" {
  for_each = var.ipsets

  name    = each.key
  comment = each.value.comment

  dynamic "cidr" {
    for_each = each.value.cidrs
    content {
      name    = cidr.value.cidr
      nomatch = cidr.value.nomatch
      comment = cidr.value.comment
    }
  }
}

# The group every agent NIC carries (plan A5 "Inner layer"). The provider credential has no Sys.* privilege,
# so the Relay VM agent can neither read nor change it; the host guard of D14 compares it with the hash.
resource "proxmox_virtual_environment_cluster_firewall_security_group" "agent_egress" {
  depends_on = [proxmox_virtual_environment_firewall_ipset.cluster]

  name    = var.agent_group.name
  comment = var.agent_group.comment

  dynamic "rule" {
    for_each = var.agent_group.rules
    content {
      type    = rule.value.type
      action  = rule.value.action
      dest    = rule.value.dest
      proto   = rule.value.proto
      dport   = rule.value.dport
      log     = rule.value.log
      comment = rule.value.comment
    }
  }
}

# cluster.fw [RULES]: host rules for every node. With every policy ACCEPT they change nothing that is admitted;
# they exist so that the rule set is complete and reviewed before any policy becomes DROP (S21d).
resource "proxmox_virtual_environment_firewall_rules" "hosts" {
  depends_on = [proxmox_virtual_environment_firewall_ipset.cluster]

  dynamic "rule" {
    for_each = var.host_rules
    content {
      type    = rule.value.type
      action  = rule.value.action
      source  = rule.value.source
      dest    = rule.value.dest
      proto   = rule.value.proto
      dport   = rule.value.dport
      log     = rule.value.log
      comment = rule.value.comment
    }
  }
}

resource "proxmox_virtual_environment_node_firewall" "host" {
  for_each = toset(var.pve_nodes)

  node_name                  = each.key
  enabled                    = var.host_options.enable
  nf_conntrack_allow_invalid = var.host_options.nf_conntrack_allow_invalid
  nftables                   = var.host_options.nftables
}

resource "proxmox_virtual_environment_cluster_firewall" "datacenter" {
  # Last: the switch is written only after the sets, the rules, the group and every host.fw exist.
  depends_on = [
    proxmox_virtual_environment_firewall_ipset.cluster,
    proxmox_virtual_environment_cluster_firewall_security_group.agent_egress,
    proxmox_virtual_environment_firewall_rules.hosts,
    proxmox_virtual_environment_node_firewall.host,
  ]

  enabled        = var.datacenter.enable
  ebtables       = true # the Proxmox default, stated so that a plan shows it
  input_policy   = var.datacenter.policy_in
  output_policy  = var.datacenter.policy_out
  forward_policy = var.datacenter.policy_forward

  # NIC-level drops are logged (plan S21b). The Proxmox default limit, stated: one line a second after a
  # burst of five, so a guest cannot fill the host journal.
  log_ratelimit {
    enabled = true
    burst   = 5
    rate    = "1/second"
  }

  lifecycle {
    precondition {
      condition     = var.datacenter.enable == false || var.allow_datacenter_enable == true
      error_message = "The datacenter firewall is not enabled by this stage. S21c enables it, in its window, with a dead-man timer armed on every host and no agent VM in existence."
    }
  }
}
