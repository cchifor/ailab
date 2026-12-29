###############################################################################
# Dedicated Talos AGENT node pool — one Talos worker VM per Proxmox host.
# AgentForge v2 compute pool (labelled ailab.io/agent-pool, tainted dedicated=agent). These are
# Talos WORKERS that JOIN the existing `ai` cluster (VIP .40) — NOT a new cluster. The join reuses
# the existing cluster machine_secrets (read from infra/ remote state in talos.tf); a fresh
# talos_machine_secrets here would fork the PKI and the worker would never join. See ADR 0019 + the
# spec's Option B. Structurally the VM block mirrors dev-workers/main.tf but is Talos-shaped like
# the CP vms.tf (nocloud raw import, serial console, guest agent on, NO cloud-init user_account —
# Talos reads only the nocloud static IP).
#
# P1 = PLAIN pool (no Kata/gVisor extensions yet; those are P2 image-factory artifacts). Sizing +
# cpu.type=host are already set so the SAME VMs gain Kata in P2 without a reshape.
###############################################################################

resource "proxmox_virtual_environment_vm" "agent" {
  for_each = var.agent_nodes

  name      = "talos-${each.key}"
  vm_id     = each.value.vm_id
  node_name = each.value.node_name
  pool_id   = "ailab"
  tags      = ["talos", "k8s", "worker", "agent"]

  agent {
    enabled = true # Talos ships qemu-guest-agent (siderolabs/qemu-guest-agent extension, baked in the image)
  }
  stop_on_destroy = true

  cpu {
    cores = var.agent_node_cores
    # type=host REQUIRED so the host's nested SVM passes through to the guest — Kata's QEMU microVM
    # (P2) needs /dev/kvm inside this worker, which also requires `kvm_amd nested=1` on the Proxmox
    # host (operator prereq, docs/runbooks/agent-nodes.md). Homogeneous CPUs; no live migration.
    type = "host"
  }

  memory {
    dedicated = var.agent_node_memory_mib # no balloon: Kata microVMs want a stable RAM floor (Talos has no hotplug either)
  }

  scsi_hardware = "virtio-scsi-single"

  disk {
    datastore_id = var.vm_datastore
    import_from  = "${var.image_datastore}:import/talos-${var.talos_version}-nocloud-amd64.raw"
    interface    = "scsi0"
    size         = var.agent_node_disk_gb
    file_format  = "raw"
    iothread     = true
    discard      = "on"
  }

  # vlan_id null (no agent_nodes[*].vlan_id) = bpg's default 0 = untagged, as in state today: no change.
  # A tag change is NOT hidden by ignore_changes: it plans as an in-place update of this block.
  network_device {
    bridge  = var.bridge
    vlan_id = each.value.vlan_id
  }

  # Static IP on first boot via nocloud cloud-init (Talos nocloud reads this); the machine-config
  # (worker.yaml.tftpl) also pins it. No user_account/dns — Talos ignores those.
  initialization {
    datastore_id = var.vm_datastore
    ip_config {
      ipv4 {
        # Per-node gateway / prefix override, else the module-wide value; talos.tf renders the same
        # effective values into the machine config, which is what a running node uses. initialization
        # is in ignore_changes, so a re-address also needs `qm set <vmid> --ipconfig0 ip=<ip>/<prefix>,gw=<gw>
        # --name talos-<key>` + `qm cloudinit update <vmid>` (CLAUDE.md, "Renumbering a guest takes THREE
        # edits"), and the new ip in kubernetes/edge/hostnames.yaml trusted_sources.exclude.
        address = "${each.value.ip}/${coalesce(each.value.network_prefix, var.network_prefix)}"
        gateway = coalesce(each.value.gateway, var.gateway)
      }
    }
  }

  operating_system {
    type = "l26"
  }

  serial_device {} # Talos prefers a serial console

  lifecycle {
    # disk[0].import_from: create-only (the nocloud image the disk was first imported from). Its path
    # carries var.talos_version, which now tracks the RUNNING Talos; without this every version bump
    # would show an in-place disk diff (env-pool precedent).
    ignore_changes = [initialization, disk[0].import_from] # avoid churn after first boot
  }
}
