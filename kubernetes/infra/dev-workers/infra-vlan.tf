###############################################################################
# C2 (docs/runbooks/infra-zone-move.md): the operator VM moves from Home (192.168.0.N, untagged) to the Infra VLAN
# (VLAN 2, 192.168.2.0/24, gateway 192.168.2.1), keeping its host number (docs/network-plan.md, the Infra table).
#
# Opt-in per VM, as lab_vlan_guests is for the dev workers (lab-vlan.tf): the entry in dev_worker_nodes keeps its
# Home ip, from which this file derives the Infra address, and only a name in infra_vlan_guests is placed on Infra.
# Operator entries only: a dev worker's place is the Lab VLAN (lab-vlan.tf).
#
# The NIC's tag is set BY HAND (`qm set <vmid> --net0 <same value>,tag=2` with the VM stopped), not by an apply of
# this module: tofu runs on the operator VM, and an in-place NIC update applied from the VM it retags cuts the
# apply's own connection while the local state is written. The name is added here once the VM runs tagged, so the
# module's plan then shows no change for it. Before that hand step, a plan with the name listed shows the NIC
# update (vlan 0 -> 2): never apply it.
#
# The undo is by hand, in the move's order (docs/runbooks/dev-workers.md): the guest's netplan and the Home ipconfig0,
# a graceful stop, net0 without the tag, a start. The same change takes the name out of infra_vlan_guests. Otherwise
# a full apply retags the NIC to VLAN 2.
###############################################################################

variable "infra_vlan_guests" {
  description = "C2: the dev_worker_nodes operator entries on the Infra VLAN 2 (192.168.2.<host number>/24). Every other operator VM stays on Home, untagged. Listed only once the VM runs tagged (infra-vlan.tf's header)."
  type        = list(string)
  default     = ["dev-operator"]
  validation {
    condition     = length(distinct(var.infra_vlan_guests)) == length(var.infra_vlan_guests) && alltrue([for n in var.infra_vlan_guests : can(regex("^(dev-operator|operator-[0-9]+)$", n))])
    error_message = "infra_vlan_guests: each entry is an operator VM name (dev-operator or operator-N), at most once; a dev worker's place is lab_vlan_guests."
  }
}

locals {
  # The Infra VLAN, as docs/network-plan.md's Infra table has it. /24, the network's own prefix.
  infra_vlan = { vlan_id = 2, subnet = "192.168.2.0/24", gateway = "192.168.2.1", network_prefix = 24 }
}
