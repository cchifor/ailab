###############################################################################
# Dedicated PR-reviewer VMs — the automatic review bots' home, isolated from the
# dev workers so feature work and reviews never contend (operator-directed,
# 2026-09-02). Guest config: ansible/reviewers.yml. Provider auth: same tofu API
# token as the dev-workers/runners/Talos modules.
###############################################################################

resource "proxmox_virtual_environment_download_file" "ubuntu_cloud" {
  content_type = "import"
  datastore_id = var.image_datastore
  node_name    = "ai-node3" # both reviewers live here; download once on the target node
  url          = var.ubuntu_cloud_image_url
  file_name    = var.ubuntu_cloud_image_file
  overwrite    = false
}

resource "proxmox_virtual_environment_vm" "reviewer" {
  # reviewer_nodes with each VM's effective network (lab-vlan.tf, C1): the same keys, so the same addresses.
  for_each = local.reviewer_nodes

  name      = each.value.hostname
  vm_id     = each.value.vm_id
  node_name = each.value.node_name
  pool_id   = "ailab"
  tags      = ["vm", "reviewer", "llm", "ailab"]

  # Minimal cloud image ships no qemu-guest-agent (same as dev-workers): leave disabled
  # or bpg blocks apply waiting on an agent that never reports.
  agent {
    enabled = false
  }
  stop_on_destroy = true

  cpu {
    cores = var.reviewer_cores
    type  = "host"
  }

  # FIXED memory, no balloon: tiny steady footprint, and fixed sizing keeps the node
  # budget arithmetic honest after the 2026-09-01 balloon-floor incident on node2.
  memory {
    dedicated = var.reviewer_memory_mib
  }

  scsi_hardware = "virtio-scsi-single"

  disk {
    datastore_id = var.vm_datastore
    import_from  = proxmox_virtual_environment_download_file.ubuntu_cloud.id
    interface    = "scsi0"
    size         = var.reviewer_rootfs_gb
    iothread     = true
    discard      = "on"
  }

  # vlan_id null (a VM not in lab_vlan_guests, lab-vlan.tf) = bpg's default 0 = untagged. A tag change is NOT
  # hidden by ignore_changes: it plans as an in-place update of this block.
  network_device {
    bridge  = var.bridge
    vlan_id = each.value.vlan_id
  }

  initialization {
    datastore_id = var.vm_datastore
    ip_config {
      ipv4 {
        # The Lab gateway / prefix for a reviewer in lab_vlan_guests (lab-vlan.tf), else the module-wide value.
        # initialization is in ignore_changes, so on a live VM these change nothing and never show in a plan. A re-address
        # also needs the guest's netplan and `qm set <vmid> --ipconfig0 ip=<ip>/<prefix>,gw=<gw> --name <hostname>`
        # + `qm cloudinit update <vmid>` (CLAUDE.md, "Renumbering a guest takes THREE edits").
        address = "${each.value.ip}/${coalesce(each.value.network_prefix, var.network_prefix)}"
        gateway = coalesce(each.value.gateway, var.gateway)
      }
    }
    dns {
      domain  = var.dns_domain
      servers = var.nameservers
    }
    user_account {
      username = "c4" # same admin user as the dev workers; ansible_user
      keys     = [var.reviewer_ssh_public_key]
    }
  }

  operating_system {
    type = "l26"
  }

  lifecycle {
    ignore_changes = [initialization]
    # C1 (lab-vlan.tf): every name in lab_vlan_guests is a VM of this map, and a listed VM's entry still has its
    # Home address (192.168.0.N), the host number its Lab address keeps.
    precondition {
      condition     = length(setsubtract(var.lab_vlan_guests, keys(var.reviewer_nodes))) == 0
      error_message = "lab_vlan_guests names ${jsonencode(setsubtract(var.lab_vlan_guests, keys(var.reviewer_nodes)))}, not in reviewer_nodes."
    }
    precondition {
      condition     = !contains(var.lab_vlan_guests, each.key) || can(regex("^192\\.168\\.0\\.[0-9]+$", var.reviewer_nodes[each.key].ip))
      error_message = "reviewer_nodes[\"${each.key}\"].ip must stay its Home address (192.168.0.N): lab_vlan_guests derives the Lab address from it."
    }
  }
}
