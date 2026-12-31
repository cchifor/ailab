# The agent VNets of the Relay agent VMs, as Proxmox SDN objects.
#
# DRAFT for review. Stage S20b of the VM-per-agent provider plan (relay repository,
# docs/plans/2026-12-25-vm-provider/plan.md, sections A5 and B). Runbook: docs/runbooks/relay-agent-sdn.md.
# Nothing here has been planned or applied. The operator applies it, one host first, in a control-plane
# maintenance window (OA4), with the dead-man timer of scripts/relay-agent-sdn-deadman.sh armed on EVERY host.
#
# Per host with `apply: true` in vnets.yaml, all through the API (/etc/pve/sdn/*.cfg):
#   a Simple zone   nodes = [that host], no IPAM and no DHCP of Proxmox (guard.tf)
#   a VNet          in that zone, "Isolate Ports" on
#   a subnet        the /24, the gateway (the host carries it on the VNet bridge), no SNAT by Proxmox
# and then one SDN apply, which is the step that changes the hosts: Proxmox regenerates
# /etc/network/interfaces.d/sdn and reloads networking on every host of the cluster.
#
# What it does not do:
#   - attach a VM. No VM is attached to a VNet in this stage; the lease check is S20e, after the outer filter;
#   - give an address to a VM, or answer its DNS: relay-agent-vnet-dns.service on the host does (S20c, which goes first);
#   - filter or translate anything. The host outer filter is S20e, the NIC group is S21b. A VNet with no outer
#     table forwards to every network its host can route to, so the runbook requires the table loaded on every
#     host BEFORE the first apply here (precondition 10; it loads by interface name, before the bridge
#     exists), and no VM is attached in this stage either way;
#   - set disable_ipv6 on the VNet bridges: a sysctl, in S20e. No IPv6 subnet or range is declared here;
#   - grant SDN.Use to the provider token (S19, D12). `sdn_use_acl_paths` prints the paths.
#
# One zone per host, not one zone for the three: see the runbook, "One zone per host".

# Destroyed LAST on a full destroy, because every zone depends on it: its `on_destroy` apply is what makes
# Proxmox remove the bridges after the objects are gone. It applies nothing when it is created.
resource "proxmox_sdn_applier" "finalizer" {
  count = length(local.hosts) > 0 ? 1 : 0

  on_create  = false
  on_destroy = true

  depends_on = [terraform_data.guard]
}

resource "proxmox_sdn_zone_simple" "agent" {
  for_each = local.hosts

  id    = each.value.zone
  nodes = [each.key]

  depends_on = [proxmox_sdn_applier.finalizer]
}

resource "proxmox_sdn_vnet" "agent" {
  for_each = local.hosts

  id   = each.value.vnet
  zone = proxmox_sdn_zone_simple.agent[each.key].id

  alias = "relay agent VMs on ${each.key}"

  # "Isolate Ports" (plan A5, "Several agents on one VNet"): a guest port reaches the bridge itself and no
  # other guest port. It is local to the host, and a guest takes it at its next start.
  isolate_ports = local.fixed.isolate_ports
  vlan_aware    = local.fixed.vlan_aware
}

resource "proxmox_sdn_subnet" "agent" {
  for_each = local.hosts

  vnet    = proxmox_sdn_vnet.agent[each.key].id
  cidr    = each.value.cidr
  gateway = each.value.gateway

  # The host rewrites agent traffic that leaves through its uplink to its own LAN address (plan A5, "Position"), so
  # agents reach the edge as 192.168.0.2, .3 or .4 (S20d). The host's OUTER TABLE does it, not Proxmox: see guard.tf.
  snat = local.fixed.snat
}

# The SDN apply (PUT /cluster/sdn). Created after every object, and replaced, so applied again, whenever
# terraform_data.config changes (a new host, new values, a higher `apply_round`) or an object is changed in place. The last is a
# repair: somebody changed the object in Proxmox, the values here are the same, and without an apply the repair would stay pending
# there and reach no host. It applies nothing on destroy: the finalizer does that, after the objects.
resource "proxmox_sdn_applier" "apply" {
  count = length(local.hosts) > 0 ? 1 : 0

  on_create  = true
  on_destroy = false

  depends_on = [
    proxmox_sdn_zone_simple.agent,
    proxmox_sdn_vnet.agent,
    proxmox_sdn_subnet.agent,
  ]

  lifecycle {
    replace_triggered_by = [
      terraform_data.config,
      proxmox_sdn_zone_simple.agent,
      proxmox_sdn_vnet.agent,
      proxmox_sdn_subnet.agent,
    ]
  }
}
