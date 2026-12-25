# Relay agent VMs (VM-per-agent provider): the operator's choices and the privilege sets.
#
# DRAFT for review. Nothing here is applied from a workstation; where `tofu apply` runs is an
# operator decision (docs/runbooks/relay-agent-vm-proxmox-identity.md, "Where the apply runs").
#
# This file holds variables, locals and outputs only, and names no provider resource, so it can be
# validated with no provider and no credential. The resources are in relay-agent-vm.tf.
#
# The privilege sets are the "Resulting ACL table for S19" of the relay repository's
# packages/vm-provider-proxmox/README.md (privilege note, from the Proxmox VE 9.3.1 API schema).
# Change them there first, then here.
#
# No value below is a secret. The user, its tokens and every ACL are created by the operator with
# `pveum` (the runbook), so that no token secret reaches OpenTofu state.
#
# A choice that is not a secret (the VMID bands, the template VMID, the bridge and tag) is recorded
# by changing the DEFAULT here in a reviewed pull request, not in the gitignored terraform.tfvars.

# ---- Owner decisions that change the privilege set ----

variable "relay_agent_vm_enrolment_mode" {
  description = "Owner decision O12. delivered-secret grants VM.GuestAgent.FileWrite; attested-key grants VM.GuestAgent.FileRead instead."
  type        = string
  default     = "delivered-secret"

  validation {
    condition     = contains(["delivered-secret", "attested-key"], var.relay_agent_vm_enrolment_mode)
    error_message = "relay_agent_vm_enrolment_mode must be delivered-secret or attested-key."
  }
}

variable "relay_agent_vm_network_owner" {
  description = "Owner decision O13. template: the template carries the NIC and the firewall, and the token gets no VM.Config.Network. backend: adds VM.Config.Network on the pool, which lets the token change a NIC's bridge, tag, firewall flag and MAC."
  type        = string
  default     = "template"

  validation {
    condition     = contains(["template", "backend"], var.relay_agent_vm_network_owner)
    error_message = "relay_agent_vm_network_owner must be template or backend."
  }
}

# ---- Names ----

variable "relay_agent_vm_pool_id" {
  description = "Proxmox pool of the production agent VMs and holder VMs. The template is never a member."
  type        = string
  default     = "relay-agent-vms"

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]*$", var.relay_agent_vm_pool_id))
    error_message = "relay_agent_vm_pool_id must be a flat Proxmox pool id."
  }
}

variable "relay_agent_vm_test_pool_id" {
  description = "Proxmox pool of the test VMs of the live stages S22 to S25. Removed with the test token."
  type        = string
  default     = "relay-agent-vms-test"

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]*$", var.relay_agent_vm_test_pool_id))
    error_message = "relay_agent_vm_test_pool_id must be a flat Proxmox pool id."
  }
}

variable "relay_agent_vm_node" {
  description = "The one node agent VMs run on. ai-node3 is the only node whose thin pool zeroes reused blocks (ansible/roles/pve_base/defaults/main.yml, pve_thin_pool_zero)."
  type        = string
  default     = "ai-node3"
}

variable "relay_agent_vm_storage_id" {
  description = "Dedicated Proxmox storage id for agent disks, restricted to relay_agent_vm_node. The operator creates it (runbook, 'Storage'); this module does not. Never local-lvm or qnap-nfs."
  type        = string
  default     = "relay-agent"

  validation {
    condition     = !contains(["local", "local-lvm", "qnap-nfs"], var.relay_agent_vm_storage_id)
    error_message = "relay_agent_vm_storage_id must be a dedicated storage id, not local, local-lvm or qnap-nfs."
  }
}

# ---- Operator decisions with no default ----

variable "relay_agent_vm_vmid_band" {
  description = "Reserved VMID band of production agent and holder VMs, inclusive. Operator decides (runbook, 'VMID band'). Must avoid 4000-6999, where every existing guest of ailab and cloudlab lives (CLAUDE.md, Inventory)."
  type = object({
    lower = number
    upper = number
  })
  default = null

  validation {
    condition = var.relay_agent_vm_vmid_band == null ? true : (
      floor(var.relay_agent_vm_vmid_band.lower) == var.relay_agent_vm_vmid_band.lower &&
      floor(var.relay_agent_vm_vmid_band.upper) == var.relay_agent_vm_vmid_band.upper &&
      var.relay_agent_vm_vmid_band.lower >= 100 &&
      var.relay_agent_vm_vmid_band.upper <= 999999999 &&
      var.relay_agent_vm_vmid_band.lower <= var.relay_agent_vm_vmid_band.upper &&
      (var.relay_agent_vm_vmid_band.upper < 4000 || var.relay_agent_vm_vmid_band.lower > 6999)
    )
    error_message = "relay_agent_vm_vmid_band must be whole numbers with 100 <= lower <= upper <= 999999999, outside 4000-6999."
  }
}

variable "relay_agent_vm_test_vmid_band" {
  description = "VMID sub-band of the test VMs of S22 to S25, inclusive, disjoint from the production band. Operator decides."
  type = object({
    lower = number
    upper = number
  })
  default = null

  validation {
    condition = var.relay_agent_vm_test_vmid_band == null ? true : (
      floor(var.relay_agent_vm_test_vmid_band.lower) == var.relay_agent_vm_test_vmid_band.lower &&
      floor(var.relay_agent_vm_test_vmid_band.upper) == var.relay_agent_vm_test_vmid_band.upper &&
      var.relay_agent_vm_test_vmid_band.lower >= 100 &&
      var.relay_agent_vm_test_vmid_band.upper <= 999999999 &&
      var.relay_agent_vm_test_vmid_band.lower <= var.relay_agent_vm_test_vmid_band.upper &&
      (var.relay_agent_vm_test_vmid_band.upper < 4000 || var.relay_agent_vm_test_vmid_band.lower > 6999)
    )
    error_message = "relay_agent_vm_test_vmid_band must be whole numbers with 100 <= lower <= upper <= 999999999, outside 4000-6999."
  }
}

variable "relay_agent_vm_template_vmid" {
  description = "VMID of the agent template on relay_agent_vm_node. Operator decides at the template import (S18b). Outside both bands and outside both pools."
  type        = number
  default     = null

  validation {
    condition = var.relay_agent_vm_template_vmid == null ? true : (
      floor(var.relay_agent_vm_template_vmid) == var.relay_agent_vm_template_vmid &&
      var.relay_agent_vm_template_vmid >= 100 &&
      var.relay_agent_vm_template_vmid <= 999999999
    )
    error_message = "relay_agent_vm_template_vmid must be a whole number from 100 to 999999999."
  }
}

variable "relay_agent_vm_bridge" {
  description = "Host bridge of the agent segment on relay_agent_vm_node. Operator decides (O1); docs/network-plan.md is the registry and S20b makes the change. No default on purpose."
  type        = string
  default     = null
}

variable "relay_agent_vm_vlan_tag" {
  description = "VLAN tag of the agent segment on relay_agent_vm_bridge, or null when the bridge itself is the segment. Operator decides (O1); docs/network-plan.md. No default on purpose."
  type        = number
  default     = null

  validation {
    condition = var.relay_agent_vm_vlan_tag == null ? true : (
      floor(var.relay_agent_vm_vlan_tag) == var.relay_agent_vm_vlan_tag &&
      var.relay_agent_vm_vlan_tag >= 1 &&
      var.relay_agent_vm_vlan_tag <= 4094
    )
    error_message = "relay_agent_vm_vlan_tag must be a whole number from 1 to 4094."
  }
}

variable "relay_agent_vm_sdn_zone" {
  description = "SDN zone that holds the host bridges in ACL paths. 'localnetwork' is from general knowledge, not from the API schema; the runbook confirms it on the host."
  type        = string
  default     = "localnetwork"
}

variable "relay_agent_vm_lan_bridge" {
  description = "The flat-LAN bridge. SDN.Use is never granted on it as a whole."
  type        = string
  default     = "vmbr0"
}

locals {
  # One role per ACL path, so that no path carries a privilege meant for another.
  relay_agent_vm_roles = {
    RelayAgentVmPool = concat(
      [
        "VM.Allocate",
        "VM.Audit",
        "VM.PowerMgmt",
        "VM.Config.Options",
        "VM.Config.CPU",
        "VM.Config.Memory",
        "VM.Config.Disk",
      ],
      var.relay_agent_vm_enrolment_mode == "delivered-secret" ? ["VM.GuestAgent.FileWrite"] : ["VM.GuestAgent.FileRead"],
      var.relay_agent_vm_network_owner == "backend" ? ["VM.Config.Network"] : [],
    )
    RelayAgentVmTemplate = ["VM.Clone", "VM.Audit"]
    RelayAgentVmStorage  = ["Datastore.AllocateSpace", "Datastore.Audit"]
    RelayAgentVmBridge   = ["SDN.Use"]
  }

  # /sdn/zones/<zone>/<bridge>[/<tag>]. Null until the operator has decided O1.
  relay_agent_vm_sdn_path = var.relay_agent_vm_bridge == null ? null : join("/", compact([
    "/sdn/zones",
    var.relay_agent_vm_sdn_zone,
    var.relay_agent_vm_bridge,
    var.relay_agent_vm_vlan_tag == null ? "" : tostring(var.relay_agent_vm_vlan_tag),
  ]))

  relay_agent_vm_template_path = var.relay_agent_vm_template_vmid == null ? null : "/vms/${var.relay_agent_vm_template_vmid}"

  # The rows the operator applies with `pveum acl modify ... --propagate 0`, once for the user and
  # once for its token (a privilege-separated token holds the intersection of the two).
  relay_agent_vm_acl_rows = {
    for set, pool in {
      production = var.relay_agent_vm_pool_id
      test       = var.relay_agent_vm_test_pool_id
      } : set => [
      { path = "/pool/${pool}", role = "RelayAgentVmPool" },
      { path = local.relay_agent_vm_template_path, role = "RelayAgentVmTemplate" },
      { path = "/storage/${var.relay_agent_vm_storage_id}", role = "RelayAgentVmStorage" },
      { path = local.relay_agent_vm_sdn_path, role = "RelayAgentVmBridge" },
    ]
  }

  relay_agent_vm_bands_disjoint = (
    var.relay_agent_vm_vmid_band == null || var.relay_agent_vm_test_vmid_band == null
    ) ? true : (
    var.relay_agent_vm_vmid_band.upper < var.relay_agent_vm_test_vmid_band.lower ||
    var.relay_agent_vm_test_vmid_band.upper < var.relay_agent_vm_vmid_band.lower
  )

  relay_agent_vm_template_outside_bands = var.relay_agent_vm_template_vmid == null ? true : alltrue([
    for band in [var.relay_agent_vm_vmid_band, var.relay_agent_vm_test_vmid_band] :
    band == null ? true : (var.relay_agent_vm_template_vmid < band.lower || var.relay_agent_vm_template_vmid > band.upper)
  ])
}

output "relay_agent_vm_roles" {
  description = "Role id to privilege list, as created by this module."
  value       = local.relay_agent_vm_roles
}

output "relay_agent_vm_acl_rows" {
  description = "ACL rows for the operator's pveum commands, per token set. A null path is a decision not yet recorded."
  value       = local.relay_agent_vm_acl_rows

  precondition {
    condition     = var.relay_agent_vm_pool_id != var.relay_agent_vm_test_pool_id
    error_message = "The test pool must not be the production pool."
  }

  precondition {
    condition     = !(var.relay_agent_vm_bridge == var.relay_agent_vm_lan_bridge && var.relay_agent_vm_vlan_tag == null)
    error_message = "SDN.Use must not be granted on the flat-LAN bridge as a whole. Name the agent bridge, or the agent VLAN tag on it."
  }
}

output "relay_agent_vm_scope" {
  description = "The non-secret site values the VM agent's ProxmoxScope is configured with. Null fields are decisions not yet recorded."
  value = {
    node           = var.relay_agent_vm_node
    storage        = var.relay_agent_vm_storage_id
    template_vmid  = var.relay_agent_vm_template_vmid
    pool           = var.relay_agent_vm_pool_id
    vmid_band      = var.relay_agent_vm_vmid_band
    test_pool      = var.relay_agent_vm_test_pool_id
    test_vmid_band = var.relay_agent_vm_test_vmid_band
  }

  precondition {
    condition     = local.relay_agent_vm_bands_disjoint
    error_message = "The test VMID sub-band must be disjoint from the production band."
  }

  precondition {
    condition     = local.relay_agent_vm_template_outside_bands
    error_message = "The template VMID must lie outside both VMID bands."
  }
}
