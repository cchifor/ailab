###############################################################################
# Interactive dev-worker VMs, plus the operator VM (dev-operator, role "operator").
# Ubuntu 24.04 boxes that run Claude Code + Codex inside tmux for interactive,
# persistent agent development (the ailab port of the homelab "claude-worker" VMs).
# Guest config is applied by the ansible role `dev_worker` (just dev-workers).
# Provider: bpg/proxmox ~> 0.109 (api_token + ssh, same as the runners + Talos modules).
###############################################################################

# Ubuntu 24.04 LTS (noble) cloud image, downloaded ONCE to the shared qnap-nfs datastore
# (mounted on all nodes), so every node's VM imports the same file. DISTINCT filename from the
# runners module's copy so a destroy of either module can't delete the other's image (see variables).
resource "proxmox_virtual_environment_download_file" "ubuntu_cloud" {
  content_type = "import" # VM disk import_from requires the source in the "import" content type (NOT iso)
  datastore_id = var.image_datastore
  node_name    = var.image_download_node
  url          = var.ubuntu_cloud_image_url
  file_name    = var.ubuntu_cloud_image_file
  overwrite    = false
}

resource "proxmox_virtual_environment_vm" "dev_worker" {
  # dev_worker_nodes with each VM's effective network (lab-vlan.tf, C1): the same keys, so the same addresses.
  for_each = local.dev_worker_nodes

  name      = each.value.hostname
  vm_id     = each.value.vm_id
  node_name = each.value.node_name
  pool_id   = "ailab"
  # `role` is "dev" unless the entry says otherwise (dev-operator is "operator"), so the four original
  # workers keep exactly the tags they were created with.
  tags = ["vm", each.value.role, "agent", "claude-code", "ailab"]

  # The minimal Ubuntu cloud image does NOT ship qemu-guest-agent, so leave the agent disabled:
  # with it enabled, bpg would block `apply` waiting for an agent that never reports, then time out.
  # The static IP comes from cloud-init (below), not the agent. The dev_worker role installs +
  # enables qemu-guest-agent on the guest; flip this to true afterward if you want PVE<->agent info.
  agent {
    enabled = false
  }
  stop_on_destroy = true

  # cores: the module scalar unless the entry overrides it. units: the PVE CPU weight (cpuunits),
  # set only where an entry asks for it; null leaves the attribute to the provider/PVE default, so
  # the original workers see no change.
  cpu {
    cores = coalesce(each.value.cores, var.dev_worker_cores)
    units = each.value.cpu_units
    type  = "host" # homogeneous CPUs; no live migration (dev workers are rebuildable)
  }

  # Ballooning: VM floats between floating (idle floor) and dedicated (load ceiling), so idle
  # dev workers return RAM to the host. The default floor is a module scalar, kept low because the
  # heavyweight LLMs on node2/node3 are now idle-unloaded (llama-swap), so ballooning actually works
  # and inflates a busy worker toward the ceiling. See variables.tf + docs/runbooks/dev-workers.md.
  # Floor and ceiling are the uniform scalars UNLESS this worker carries an override: ai-node1's
  # workers pin a high floor (that node is oversubscribed enough that ballooning never inflates them;
  # dev-worker-3 12 GiB, dev-worker-1 16 GiB since 2026-10-09) and dev-worker-4 (vmid 4205, ex-dev-worker-5) pins 6 GiB (node2) — see the notes on dev_worker_nodes in variables.tf. `memory` is deliberately NOT in lifecycle.ignore_changes below: ignoring it
  # would stop tofu managing memory at all and hide the next divergence, where codifying the
  # override keeps the drift visible and reviewable.
  memory {
    dedicated = coalesce(each.value.memory_mib, var.dev_worker_memory_mib)
    floating  = coalesce(each.value.memory_floating_mib, var.dev_worker_memory_floating_mib)
  }

  scsi_hardware = "virtio-scsi-single"

  # Root disk (scsi0): imported from the Ubuntu cloud image; cloud-init growpart expands it.
  disk {
    datastore_id = var.vm_datastore
    import_from  = proxmox_virtual_environment_download_file.ubuntu_cloud.id
    interface    = "scsi0"
    size         = var.dev_worker_rootfs_gb
    iothread     = true
    discard      = "on"
  }

  # Data disk (scsi1): blank raw volume (no import_from). The dev_worker role mkfs's it (ext4 on the
  # whole disk, no partition) and mounts it at /workspace (and relocates docker's data-root there),
  # keeping agent/build churn off the small OS disk. bpg keys disks by `interface`, not block order,
  # so scsi0/scsi1 are stable. Size = the worker's workspace_gb override, else the uniform default.
  # A grow by `qm resize` was online (dev-worker-2, 2026-12-20; an apply of one is untested on a running
  # worker): runbook dev-workers.md "Growing one worker's /workspace".
  disk {
    datastore_id = var.vm_datastore
    interface    = "scsi1"
    size         = coalesce(each.value.workspace_gb, var.dev_worker_workspace_gb)
    iothread     = true
    discard      = "on"
  }

  # vlan_id null (a VM in neither lab_vlan_guests nor infra_vlan_guests) = bpg's default 0 = untagged, as in state today: no
  # change. A tag change is NOT hidden by ignore_changes: it plans as an in-place update of this block.
  network_device {
    bridge  = var.bridge
    vlan_id = each.value.vlan_id
  }

  # Static IP + the ansible SSH key, both via cloud-init on first boot. The `c4` user is created by
  # Proxmox cloud-init as a passwordless sudoer with this key (same mechanism the runners module
  # uses for `ubuntu`), so `ssh c4@<ip>` and `just dev-workers` (ansible) work on first boot with
  # no manual step. The dev_worker role does NOT recreate c4; it only augments its groups.
  initialization {
    datastore_id = var.vm_datastore
    ip_config {
      ipv4 {
        # The Lab gateway / prefix for a worker in lab_vlan_guests (lab-vlan.tf), else the module-wide value.
        # initialization is in ignore_changes, so on a live VM these change nothing and never show in a plan. A re-address
        # also needs the guest's netplan and `qm set <vmid> --ipconfig0 ip=<ip>/<prefix>,gw=<gw> --name <hostname>`
        # + `qm cloudinit update <vmid>` (CLAUDE.md, "Renumbering a guest takes THREE edits";
        # docs/runbooks/dev-workers.md, IP renumber: the new instance-id regenerates the SSH host keys).
        address = "${each.value.ip}/${coalesce(each.value.network_prefix, var.network_prefix)}"
        gateway = coalesce(each.value.gateway, var.gateway)
      }
    }
    dns {
      domain  = var.dns_domain
      servers = var.nameservers
    }
    user_account {
      username = "c4" # interactive sudo user (ansible_user), matches the homelab claude-worker
      keys     = [var.dev_worker_ssh_public_key]
    }
  }

  operating_system {
    type = "l26"
  }

  lifecycle {
    # Avoid churn after first boot (cloud-init only applies once); ignore image_datastore drift.
    ignore_changes = [initialization]
    # PVE requires balloon floor <= memory ceiling; with two independent per-worker overrides a bad
    # combination (or raising the shared floor above a lowered ceiling) is otherwise only caught by
    # a provider error at apply. Fail at plan, naming the worker.
    precondition {
      condition     = coalesce(each.value.memory_floating_mib, var.dev_worker_memory_floating_mib) <= coalesce(each.value.memory_mib, var.dev_worker_memory_mib)
      error_message = "dev_worker_nodes[\"${each.key}\"]: effective balloon floor exceeds the effective memory ceiling."
    }
    # A workspace_gb override only grows one worker: below the uniform size it is a typo or a shrink,
    # and PVE cannot shrink a disk. Fail at plan, naming the worker. This checks the shared minimum
    # only: lowering or removing an override that is above it passes here, so compare with the live size.
    precondition {
      condition     = coalesce(each.value.workspace_gb, var.dev_worker_workspace_gb) >= var.dev_worker_workspace_gb
      error_message = "dev_worker_nodes[\"${each.key}\"].workspace_gb is below dev_worker_workspace_gb: an override may only grow one worker's /workspace disk."
    }
    # C1 (lab-vlan.tf): every name in lab_vlan_guests is a VM of this map, and a listed VM's entry still has its
    # Home address (192.168.0.N), the host number its Lab address keeps.
    precondition {
      condition     = length(setsubtract(var.lab_vlan_guests, keys(var.dev_worker_nodes))) == 0
      error_message = "lab_vlan_guests names ${jsonencode(setsubtract(var.lab_vlan_guests, keys(var.dev_worker_nodes)))}, not in dev_worker_nodes."
    }
    precondition {
      condition     = !contains(var.lab_vlan_guests, each.key) || can(regex("^192\\.168\\.0\\.[0-9]+$", var.dev_worker_nodes[each.key].ip))
      error_message = "dev_worker_nodes[\"${each.key}\"].ip must stay its Home address (192.168.0.N): lab_vlan_guests derives the Lab address from it."
    }
    # C2 (infra-vlan.tf): the same for infra_vlan_guests, the operator VMs on Infra.
    precondition {
      condition     = length(setsubtract(var.infra_vlan_guests, keys(var.dev_worker_nodes))) == 0
      error_message = "infra_vlan_guests names ${jsonencode(setsubtract(var.infra_vlan_guests, keys(var.dev_worker_nodes)))}, not in dev_worker_nodes."
    }
    precondition {
      condition     = !contains(var.infra_vlan_guests, each.key) || can(regex("^192\\.168\\.0\\.[0-9]+$", var.dev_worker_nodes[each.key].ip))
      error_message = "dev_worker_nodes[\"${each.key}\"].ip must stay its Home address (192.168.0.N): infra_vlan_guests derives the Infra address from it."
    }
  }
}
