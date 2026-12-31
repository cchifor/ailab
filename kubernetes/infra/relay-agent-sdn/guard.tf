# What vnets.yaml asks for, and the refusals. This file names no Proxmox resource on purpose: it can be planned
# with the built-in provider alone, which is how the guards were exercised offline (runbook, "Offline checks").
#
# scripts/relay_agent_sdn.py is the full validator and is what CI runs. The preconditions below repeat the
# rules that matter at apply time, so that a hand-edited vnets.yaml on the applying machine is refused too.

locals {
  spec = yamldecode(file("${path.module}/vnets.yaml"))

  # One higher asks for one more apply of the same rows. A host whose SDN guard undid an apply needs that: Proxmox and the state
  # still hold the VNet, so nothing else would differ.
  apply_round = try(local.spec.apply_round, null)

  # Only the rows with `apply: true`. A row with `apply: false` creates nothing, whatever else it holds.
  hosts = { for node, row in local.spec.hosts : node => row if row.apply == true }

  row_fields = ["zone", "vnet", "cidr", "gateway", "dhcp_start", "dhcp_end"]

  incomplete = sort([
    for node, row in local.hosts : node
    if anytrue([for field in local.row_fields : try(row[field], null) == null])
  ])

  # What Proxmox gets of a row. The DHCP range is the host service's (S20c): a change of it needs no SDN apply, and an apply
  # reloads the network of all three hosts.
  sdn_rows = { for node, row in local.hosts : node => { for field in ["zone", "vnet", "cidr", "gateway"] : field => try(row[field], null) } }

  zones = [for row in values(local.hosts) : row.zone if try(row.zone, null) != null]
  vnets = [for row in values(local.hosts) : row.vnet if try(row.vnet, null) != null]

  # What every zone, VNet and subnet gets, beside its row. In the applier's trigger, so that a change here
  # is applied and not left pending.
  #
  # `snat` stays FALSE. With it Proxmox writes two iptables rules when it brings the VNet up, and one of them puts the
  # firewall bridge of EVERY guest of the host, the control planes' included, into another conntrack zone
  # (`-t raw -I PREROUTING -i fwbr+ -j CT --zone 1`). The host's outer table does both things for the agents alone:
  # scripts/relay_agent_outer_filter.py, NETWORK_CHAINS. That table is loaded before a VNet is applied, and a VNet
  # without it has no translation, so nothing on it reaches the LAN.
  #
  # A zone has NO `dhcp` and NO `ipam`, and may never get one. With `dhcp = "dnsmasq"` on any zone of the cluster, every
  # SDN apply, on EVERY host, first asserts that the package `dnsmasq` is installed, and dies before it reloads the network
  # when it is not (pve-network 1.6.5, PVE/Network/SDN/Dhcp.pm and Dhcp/Dnsmasq.pm). Only the host with the VNet gets
  # dnsmasq, and there relay-agent-vnet-dns.service runs it: docs/runbooks/relay-agent-vnet-dns.md. Proxmox reads `ipam`
  # for its own DHCP alone.
  fixed = {
    isolate_ports = true
    vlan_aware    = false
    snat          = false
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
      condition     = try(local.apply_round >= 1 && floor(local.apply_round) == local.apply_round, false)
      error_message = "vnets.yaml: apply_round must be a whole number from 1."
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
# Proxmox apply the pending SDN configuration. `replace_triggered_by` on the SDN resources alone would
# miss a host being added: a new for_each instance is a create, and only an update or a replacement triggers.
# This alone would miss a repair, where the object changes and the values do not. So main.tf names both.
resource "terraform_data" "config" {
  count = length(local.hosts) > 0 ? 1 : 0

  triggers_replace = sha256(jsonencode({ hosts = local.sdn_rows, fixed = local.fixed, round = local.apply_round }))

  depends_on = [terraform_data.guard]
}
