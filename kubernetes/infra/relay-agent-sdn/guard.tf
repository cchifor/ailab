# What vnets.yaml asks for, and the refusals. This file names no Proxmox resource on purpose: it can be planned
# with the built-in provider alone, which is how the guards were exercised offline (runbook, "Offline checks").
#
# scripts/relay_agent_sdn.py is the full validator and is what CI runs. The preconditions below repeat the
# rules that matter at apply time, so that a hand-edited vnets.yaml on the applying machine is refused too.

locals {
  spec = yamldecode(file("${path.module}/vnets.yaml"))

  # Only the rows with `apply: true`. A row with `apply: false` creates nothing, whatever else it holds.
  hosts = { for node, row in local.spec.hosts : node => row if row.apply == true }

  row_fields = ["zone", "vnet", "cidr", "gateway", "dhcp_start", "dhcp_end"]

  incomplete = sort([
    for node, row in local.hosts : node
    if anytrue([for field in local.row_fields : try(row[field], null) == null])
  ])

  zones = [for row in values(local.hosts) : row.zone if try(row.zone, null) != null]
  vnets = [for row in values(local.hosts) : row.vnet if try(row.vnet, null) != null]

  # What every zone, VNet and subnet gets, beside its row. In the applier's trigger, so that a change here
  # is applied and not left pending.
  fixed = {
    ipam          = "pve"
    dhcp          = "dnsmasq"
    isolate_ports = true
    vlan_aware    = false
    snat          = true
  }
}

resource "terraform_data" "guard" {
  input = sort(keys(local.hosts))

  lifecycle {
    precondition {
      condition     = try(local.spec.version, null) == 1
      error_message = "vnets.yaml: this module reads version 1."
    }

    precondition {
      # Two differences and not `==`: an empty set of strings does not equal the keys of an empty object.
      condition = (
        length(setsubtract(keys(local.hosts), var.apply_nodes)) == 0 &&
        length(setsubtract(var.apply_nodes, keys(local.hosts))) == 0
      )
      error_message = "apply_nodes must be exactly the hosts whose row in vnets.yaml has `apply: true`. Either the checkout is not the reviewed one, or the command names the wrong hosts."
    }

    precondition {
      condition     = length(local.incomplete) == 0
      error_message = "vnets.yaml: a row with `apply: true` has a null value: ${join(", ", local.incomplete)}. Run `python scripts/relay_agent_sdn.py check --complete`."
    }

    precondition {
      condition     = length(distinct(local.zones)) == length(local.zones) && length(distinct(local.vnets)) == length(local.vnets)
      error_message = "vnets.yaml: every host has its own zone and its own VNet. A zone's `nodes` is the only thing that keeps a VNet off the other hosts."
    }

    precondition {
      condition = alltrue([
        for row in values(local.hosts) :
        can(regex("^[a-z][a-z0-9]{0,7}$", row.zone)) && can(regex("^[a-z][a-z0-9]{0,7}$", row.vnet))
      ])
      error_message = "vnets.yaml: a zone or VNet id is not ^[a-z][a-z0-9]{0,7}$."
    }

    precondition {
      condition = alltrue([
        for row in values(local.hosts) :
        can(cidrhost(row.cidr, 0)) && endswith(row.cidr, "/24") && cidrhost(row.cidr, 0) == split("/", row.cidr)[0]
      ])
      error_message = "vnets.yaml: a cidr is not an IPv4 /24 written as its network address."
    }

    precondition {
      condition = alltrue([
        for row in values(local.hosts) : alltrue([
          for field in ["gateway", "dhcp_start", "dhcp_end"] :
          can(cidrhost("${row[field]}/24", 0)) && cidrhost("${row[field]}/24", 0) == split("/", row.cidr)[0]
        ])
      ])
      error_message = "vnets.yaml: a gateway or a DHCP range address is outside its row's /24."
    }
  }
}

# Replaced whenever what is asked for changes. The applier in main.tf is replaced with it, which is what makes
# Proxmox apply the pending SDN configuration. `replace_triggered_by` on the SDN resources themselves would
# miss a host being added: a new for_each instance is a create, and only an update or a replacement triggers.
resource "terraform_data" "config" {
  count = length(local.hosts) > 0 ? 1 : 0

  triggers_replace = sha256(jsonencode({ hosts = local.hosts, fixed = local.fixed }))

  depends_on = [terraform_data.guard]
}
