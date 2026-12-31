###############################################################################
# C1 (owner decision 2026-12-29): reviewer-1/2 move from Home (192.168.0.N, untagged) to the Lab VLAN (VLAN 3,
# 192.168.3.0/24, gateway 192.168.3.1), one at a time, each keeping its host number (docs/network-plan.md, the
# Lab table; docs/runbooks/dev-workers.md, "VLAN move (C1)").
#
# The placement is OPT-IN PER VM, so the tree says what the VMs are at every moment: a reviewer is on Lab here
# only once its name is in lab_vlan_guests. Every other VM keeps exactly its reviewer_nodes entry (the Home ip,
# no tag), and with the list empty the declaration is the VMs as they are. This module has no live state (the
# reviewers' tag is set by hand: docs/runbooks/dev-workers.md, "The reviewers (no state)"), so a reviewer's name goes
# into the list by a small PR once its hand move has passed its checks, and comes out again with its undo.
#
# For a listed reviewer the module uses vlan_id 3 (LIVE: bpg's network_device, an in-place NIC update; on a running
# VM PVE's network hotplug applies it at once), and 192.168.3.<its host number>/24 via 192.168.3.1 in cloud-init
# (initialization is in ignore_changes, so on a built VM that changes nothing: the live address is the hand
# step `qm set <vmid> --ipconfig0 ... --name <hostname>` + `qm cloudinit update <vmid>` and the guest's netplan;
# CLAUDE.md, "Renumbering a guest takes THREE edits").
###############################################################################

variable "lab_vlan_guests" {
  description = "C1: the reviewer_nodes names on the Lab VLAN 3 (192.168.3.<host number>/24). Every other VM stays on Home, untagged. Add one name per move (docs/runbooks/dev-workers.md, \"VLAN move (C1)\")."
  type        = list(string)
  default     = ["reviewer-2", "reviewer-1"]
  validation {
    condition     = length(distinct(var.lab_vlan_guests)) == length(var.lab_vlan_guests) && alltrue([for n in var.lab_vlan_guests : can(regex("^reviewer-[0-9]+$", n))])
    error_message = "lab_vlan_guests: each entry is a reviewer name (reviewer-N), at most once."
  }
}

locals {
  # The Lab VLAN, as docs/network-plan.md's Lab table has it. /24, the network's own prefix.
  lab_vlan = { vlan_id = 3, subnet = "192.168.3.0/24", gateway = "192.168.3.1", network_prefix = 24 }

  # reviewer_nodes with the effective network of each VM: a listed one gets the Lab tag, gateway, prefix and
  # its host number on the Lab subnet; any other keeps its entry's ip and no tag (bpg reads an unset vlan_id as
  # 0, the untagged NIC state holds), and the module-wide gateway and prefix (main.tf's coalesce).
  reviewer_nodes = {
    for k, v in var.reviewer_nodes : k => merge(v, contains(var.lab_vlan_guests, k) ? {
      ip             = cidrhost(local.lab_vlan.subnet, tonumber(split(".", v.ip)[3]))
      vlan_id        = local.lab_vlan.vlan_id
      gateway        = local.lab_vlan.gateway
      network_prefix = local.lab_vlan.network_prefix
      } : {
      ip             = v.ip
      vlan_id        = null
      gateway        = null
      network_prefix = null
    })
  }
}
