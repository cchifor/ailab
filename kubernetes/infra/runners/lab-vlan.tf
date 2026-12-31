###############################################################################
# C1 (owner decision 2026-12-29): the runners move from Home (192.168.0.N, untagged) to the Lab VLAN (VLAN 3,
# 192.168.3.0/24, gateway 192.168.3.1), one at a time, each keeping its host number (docs/network-plan.md, the
# Lab table; docs/runbooks/dev-workers.md, "VLAN move (C1)").
#
# The placement is OPT-IN PER RUNNER, so the tree says what the VMs are at every moment: a runner is on Lab here
# only once its name is in lab_vlan_guests. Every other runner keeps exactly its runner_nodes entry (the Home ip,
# no tag), and with the list empty a plan of this module shows no change to any runner. A runner's move is a
# small PR that adds its name, then its targeted saved plan and apply (the runbook's steps); its undo is the PR
# that takes the name out again.
#
# For a listed runner the module uses vlan_id 3 (LIVE: bpg's network_device, an in-place NIC update; on a running
# VM PVE's network hotplug applies it at once), and 192.168.3.<its host number>/24 via 192.168.3.1 in cloud-init
# (initialization is in ignore_changes, so on a built runner that changes nothing: the live address is the hand
# step `qm set <vmid> --ipconfig0 ... --name <hostname>` + `qm cloudinit update <vmid>` and the guest's netplan;
# CLAUDE.md, "Renumbering a guest takes THREE edits").
###############################################################################

variable "lab_vlan_guests" {
  description = "C1: the runner_nodes names on the Lab VLAN 3 (192.168.3.<host number>/24). Every other runner stays on Home, untagged. Add one name per move (docs/runbooks/dev-workers.md, \"VLAN move (C1)\")."
  type        = list(string)
  default     = ["ci-runner-1", "ci-runner-2", "ci-runner-3", "ci-runner-4", "ci-runner-5", "ci-runner-6", "ci-runner-9"]
  validation {
    condition     = length(distinct(var.lab_vlan_guests)) == length(var.lab_vlan_guests) && alltrue([for n in var.lab_vlan_guests : can(regex("^ci-runner-[0-9]+$", n))])
    error_message = "lab_vlan_guests: each entry is a runner name (ci-runner-N), at most once."
  }
}

locals {
  # The Lab VLAN, as docs/network-plan.md's Lab table has it. /24, the network's own prefix.
  lab_vlan = { vlan_id = 3, subnet = "192.168.3.0/24", gateway = "192.168.3.1", network_prefix = 24 }

  # runner_nodes with the effective network of each runner: a listed one gets the Lab tag, gateway, prefix and
  # its host number on the Lab subnet; any other keeps its entry's ip and no tag (bpg reads an unset vlan_id as
  # 0, the untagged NIC state holds), and the module-wide gateway and prefix (main.tf's coalesce).
  runner_nodes = {
    for k, v in var.runner_nodes : k => merge(v, contains(var.lab_vlan_guests, k) ? {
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
