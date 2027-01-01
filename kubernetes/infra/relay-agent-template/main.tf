# The agent VM template's substrate: the checksum-pinned Ubuntu cloud image on the node, and the stopped build
# VM that becomes the template. VM-per-agent provider, relay issue 1051; releases.md R0.
#
# DRAFT. Nothing here has been planned or applied. It is applied by the in-cluster applier with T-vm, from
# merged main only, after ../relay-agent-sdn (the VNet must exist).
#
# What this module does, all through the API:
#   - downloads the cloud image to the node's image storage as `import` content (Proxmox checks the SHA-256);
#   - downloads the root filesystem of the pinned relay release to the same storage in the same way. No guest has a
#     network path to that registry, so the node fetches it and the build VM finds it on a disk;
#   - creates the build VM, STOPPED: root disk imported from the cloud image, the relay release as a disk of its own, one
#     NIC on the node's agent VNet, a cloud-init drive whose user-data is the seed snippet the host tier wrote from a
#     signature-verified tag.
#
# What it does NOT do, and who does:
#   - start the VM, wait for the build, read its result, remove the cloud-init drive and the release's disk, convert it to
#     a template and write the image digest into its description: the in-cluster image-build Job. OpenTofu has no
#     wait-for-power-off, and the Ubuntu cloud image ships no guest agent, so `started = false` and the
#     attributes the Job changes are in `ignore_changes`;
#   - upload the seed: the provider can only upload a snippet over SSH to the host, which no automation may
#     use. ansible/roles/relay_agent_vm_build_seed writes it locally on the node;
#   - create a pool, a user, a token, a role or an ACL: the one-time owner bootstrap.
#
# Rebuild = change an image input in Git (image_sha256, source_commit, seed_version or apt_snapshot): the build VM is
# replaced and the Job runs again. With `protection` true that replacement is refused by Proxmox, which
# is the point of the switch. The relay release is no image input of its own: the build runs from source_commit, and what
# that commit pins is what the guest demands of the disk, byte for byte. So its pull request goes first, then
# `plan_commit`, then the release tag that moves source_commit; in another order the build ends at its first step.
#
# TO VERIFY ON THE FIRST PLAN (each fails closed, with a 403 or a provider error, and changes nothing):
#   - the download endpoint's privilege: Datastore.AllocateTemplate on the image storage plus
#     Sys.AccessNetwork on the node is what T-vm holds. The provider's documentation at v0.127.0 says the
#     resource "requires both the Sys.Audit and Sys.Modify privileges"; neither is granted to T-vm;
#   - that the same endpoint takes the registry's blob address, which has a colon in its path;
#   - reading the VNet (SDN.Audit on the zone, propagated) and using it (SDN.Use);
#   - that a pool ACL without propagation reaches the pool's member VMs for the update and delete calls;
#   - that the provider sends no cloud-init `upgrade` option when the block does not name it (only root@pam
#     may set it);
#   - that a refresh of the RUNNING build VM, before the role has installed the guest agent, only waits the
#     agent timeout below and then carries on.

locals {
  identity = yamldecode(file("${path.module}/../relay-agent-identity/identity.yaml"))

  # What one disk may do: a VM must not fill or heat the one NVMe the node's other guests use too.
  disk_limits = local.identity.capacity.disk_limits
  vnets       = yamldecode(file("${path.module}/../relay-agent-sdn/vnets.yaml"))

  # What the owner bootstrap granted T-vm its rights on, from the reviewed data at the commit being planned.
  # A null is a decision not recorded yet. Each variable must equal its row; a null equals nothing.
  granted = {
    node_name          = try(local.identity.node, null)
    build_pool_id      = try(local.identity.pools.build, null)
    template_vmid      = try(local.identity.vmid.template, null)
    vm_datastore_id    = try(local.identity.storage.vm_disk, null)
    image_datastore_id = try(local.identity.storage.image, null)
  }
  stated = {
    node_name          = var.node_name
    build_pool_id      = var.build_pool_id
    template_vmid      = var.template_vmid
    vm_datastore_id    = var.vm_datastore_id
    image_datastore_id = var.image_datastore_id
  }
  disagree = sort([
    for name, value in local.granted : name
    if value == null || try(tostring(value) != tostring(local.stated[name]), true)
  ])
  agrees = length(local.disagree) == 0

  # The node's row of the agent VNet list. The SDN workspace creates what the row names, and its outputs
  # (agent_vnets) repeat the row; reading the reviewed file keeps this module free of the other workspace's
  # state, and the data source below is what proves the VNet exists.
  vnet_row = try(local.vnets.hosts[var.node_name], null)
  vnet_id  = try(local.vnet_row.vnet, null)
  zone_id  = try(local.vnet_row.zone, null)
  vnet_set = try(local.vnet_row.apply, false) == true && local.vnet_id != null && local.zone_id != null

  seed_file_id = "${var.image_datastore_id}:snippets/${var.seed_file_name}"

  # The relay release the image is built with: the block that scripts/relay_agent_guest_units.py writes next to the one
  # reviewed digest. All null while none is pinned, and then there is no download and no disk.
  relay_release = yamldecode(file("${path.module}/../../../ansible/relay-agent-vm-image-inputs.yml")).relay_agent_vm_relay_release
  relay_rootfs  = local.relay_release.rootfs == null ? {} : { (trimprefix(local.relay_release.rootfs, "sha256:")) = local.relay_release }
  relay_pinned  = keys(local.relay_rootfs)

  # THE APPLIER MAY NOT DELETE A FILE OF THE IMAGE STORAGE. So the files of former releases stay there, some 20 MB each, and they
  # stay in the state: a digest that is not named any more would be planned for deletion, and that apply fails each time. WHOEVER
  # MOVES THE PIN ADDS THE DIGEST THAT IT LEAVES, in the same pull request, and nobody takes one out. A pin that goes back finds
  # its file in the state. scripts/tests/test_relay_agent_tofu_modules.py is red while one that main has pinned is missing.
  # Each of them is a download like the pinned one. A digest that main pinned and nobody applied is loaded once: one file more in
  # that plan, and nothing else. An estate built from scratch loads them all, so THE REGISTRY HAS TO KEEP THESE BLOBS; it deletes
  # nothing below relay/** (docs/runbooks/registry-cache.md). Another storage or node would replace them, and that plan deletes. How
  # one of them is given up without a delete: docs/runbooks/relay-agent-vm-image.md, "How the release reaches the build VM".
  former_rootfs = [
    "ccd658f8af4e6d5285cee3aef3fbfba9bdf54f5566504cec12148583dc0021bc", # v0.30.0
  ]
  relay_files = distinct(concat(local.relay_pinned, local.former_rootfs))

  # What a rebuild is keyed on. Also written into the build VM's description, so that the image-build Job can
  # tell which inputs the VM it finds was created for (image_inputs_marker in
  # kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py makes the same). While there is no time of the snapshot archive
  # the key is not in it: the number is then the one from before there was such an input, and no template is replaced for it.
  image_inputs = sha256(jsonencode({
    for name, value in {
      image_sha256  = var.image_sha256
      source_commit = var.source_commit
      seed_version  = var.seed_version
      apt_snapshot  = var.apt_snapshot
    } : name => value if name != "apt_snapshot" || value != "none"
  }))
}

# The refusals. No Proxmox resource: it can be planned with the built-in provider alone.
resource "terraform_data" "guard" {
  input = local.image_inputs

  lifecycle {
    precondition {
      condition     = try(local.identity.version, null) == 1 && try(local.vnets.version, null) == 1
      error_message = "identity.yaml and vnets.yaml: this module reads version 1 of each."
    }

    precondition {
      condition     = local.agrees
      error_message = "These variables are not what identity.yaml records, or identity.yaml still has a null there: ${join(", ", local.disagree)}. The owner bootstrap granted T-vm nothing elsewhere. Run `python3 scripts/relay_agent_identity.py check --complete`."
    }

    precondition {
      condition     = try(local.identity.template.pool, null) == "build" && var.build_pool_id != try(local.identity.pools.agent, null)
      error_message = "identity.yaml: the template belongs to the build pool, and the build pool is not the agent pool."
    }

    precondition {
      condition     = local.vnet_set
      error_message = "vnets.yaml: the node's row names no zone and VNet with `apply: true`. The SDN workspace goes first."
    }
  }
}

# Replaced whenever an image input changes; the build VM is replaced with it.
resource "terraform_data" "image_inputs" {
  triggers_replace = local.image_inputs

  depends_on = [terraform_data.guard]
}

# The disks' sizes. `disk` is in the build VM's ignore_changes, so without this a new size would change nothing.
resource "terraform_data" "disk_sizes" {
  triggers_replace = {
    root_disk_gb  = var.root_disk_gb
    cache_disk_gb = var.cache_disk_gb
  }

  depends_on = [terraform_data.guard]
}

# The VNet as Proxmox holds it. A PLAN fails here while the SDN workspace has not created it: the data source
# depends on no resource, so it is read at plan time and never deferred to the apply.
data "proxmox_sdn_vnet" "agent" {
  id = local.vnet_id

  lifecycle {
    precondition {
      condition     = local.agrees && local.vnet_set
      error_message = "vnets.yaml names no zone and VNet with `apply: true` for the node, or a variable disagrees with identity.yaml (${join(", ", local.disagree)}). The SDN workspace goes first."
    }

    postcondition {
      condition     = self.zone == local.zone_id
      error_message = "The VNet is not in the zone vnets.yaml names for this node. A zone's `nodes` is the only thing that keeps a VNet off the other hosts."
    }

    postcondition {
      condition     = self.isolate_ports == true
      error_message = "The VNet does not isolate ports: an agent VM could reach another guest port on the bridge."
    }
  }
}

# The cloud image, downloaded by the node itself (POST /nodes/{node}/storage/{storage}/download-url). ANOTHER IMAGE WOULD REPLACE THIS
# FILE, and the applier may not delete the old one: before image_sha256 moves, this resource has to keep its files as `relay_files` does.
resource "proxmox_download_file" "ubuntu_cloud" {
  # A VM disk's import_from needs the source as `import` content, not `iso`.
  content_type = "import"
  datastore_id = var.image_datastore_id
  node_name    = var.node_name
  url          = var.image_url
  file_name    = var.image_file_name

  checksum           = var.image_sha256
  checksum_algorithm = "sha256"

  # The checksum is the pin. No size comparison with the upstream, and never replace a file this module did
  # not download.
  overwrite           = false
  overwrite_unmanaged = false

  lifecycle {
    precondition {
      condition     = local.agrees
      error_message = "Not what identity.yaml records: ${join(", ", local.disagree)}."
    }
  }

  depends_on = [terraform_data.guard]
}

# The relay release's root filesystem, a plain tar: the blob that the signed manifest names, by its digest. `.raw` is the
# extension Proxmox takes for `import` content that has no disk format; the digest in the name makes another release
# another file, and the old one stays when the pin moves (`former_rootfs` above).
resource "proxmox_download_file" "relay_release" {
  for_each = toset(local.relay_files)

  content_type = "import"
  datastore_id = var.image_datastore_id
  node_name    = var.node_name
  url          = "https://registry.chifor.me/v2/relay/vm-guest/blobs/sha256:${each.key}"
  file_name    = "relay-vm-guest-${each.key}.raw"

  checksum           = each.key
  checksum_algorithm = "sha256"

  overwrite           = false
  overwrite_unmanaged = false

  lifecycle {
    precondition {
      condition     = local.agrees
      error_message = "Not what identity.yaml records: ${join(", ", local.disagree)}."
    }

    precondition {
      condition     = can(regex("^[0-9a-f]{64}$", each.key))
      error_message = "ansible/relay-agent-vm-image-inputs.yml: rootfs is no sha256 digest. Run `python3 scripts/relay_agent_guest_units.py check`."
    }
  }

  depends_on = [terraform_data.guard]
}

resource "proxmox_virtual_environment_vm" "build" {
  name        = "relay-agent-vm-build"
  description = "relay-agent-vm build VM, not yet a template. relay-image-inputs=${local.image_inputs}"

  node_name = var.node_name
  vm_id     = var.template_vmid
  pool_id   = var.build_pool_id

  # Never started here: the image-build Job starts it and waits for it to power off.
  started  = false
  on_boot  = false
  template = false

  protection = var.protection

  # The role installs qemu-guest-agent; a clone needs the option set. The short timeout bounds what a refresh
  # waits for while the VM is building and has no agent yet.
  agent {
    enabled = true
    timeout = "1m"
  }

  stop_on_destroy  = true
  purge_on_destroy = false

  cpu {
    cores = var.cores
    type  = "host" # one node, no migration; the same as the dev-workers this VM must match
  }

  memory {
    dedicated = var.memory_mib
  }

  scsi_hardware = "virtio-scsi-single"

  # Root disk: imported from the cloud image, at the profile's size. cloud-init growpart expands the partition.
  disk {
    datastore_id = var.vm_datastore_id
    import_from  = proxmox_download_file.ubuntu_cloud.id
    interface    = "scsi0"
    size         = var.root_disk_gb
    iothread     = true
    discard      = "on"

    speed {
      read       = local.disk_limits.read
      write      = local.disk_limits.write
      iops_read  = local.disk_limits.iops_read
      iops_write = local.disk_limits.iops_write
    }
  }

  # scsi1 is left free: the provider attaches the workspace volume there on each instance.

  # Cache disk (scsi2), optional: cloned and destroyed with each instance.
  dynamic "disk" {
    for_each = var.cache_disk_gb == null ? [] : [var.cache_disk_gb]

    content {
      datastore_id = var.vm_datastore_id
      interface    = "scsi2"
      size         = disk.value
      iothread     = true
      discard      = "on"

      speed {
        read       = local.disk_limits.read
        write      = local.disk_limits.write
        iops_read  = local.disk_limits.iops_read
        iops_write = local.disk_limits.iops_write
      }
    }
  }

  # The relay release (scsi3), for the build alone: the guest reads it as a tar, compares it with its own pin and unpacks it
  # (scripts/relay-agent-vm-build-guest.sh). The image-build Job takes the disk away before the VM becomes the template.
  # ITS SERIAL IS AN INPUT OF THE BUILD, and no name of the disk: the time of Ubuntu's snapshot archive that the guest brings
  # its packages to. It has to go in from here, because the seed belongs to a host release and a time has to move without one,
  # and it goes this way because it needs no further right: the serial is a setting of a disk that this module makes anyway.
  # The guest reads it before the first install and takes nothing but this form; what it used is in its result, and the Job
  # makes no template when that is another one. The serial is gone with the disk. Proxmox takes 20 characters, a time has 16.
  dynamic "disk" {
    for_each = local.relay_pinned # the pinned release alone, and none of the former ones

    content {
      datastore_id = var.vm_datastore_id
      import_from  = proxmox_download_file.relay_release[disk.value].id
      interface    = "scsi3"
      serial       = var.apt_snapshot == "none" ? null : var.apt_snapshot
      size         = ceil(local.relay_release.rootfs_bytes / pow(1024, 3))
      iothread     = true
      discard      = "on"

      speed {
        read       = local.disk_limits.read
        write      = local.disk_limits.write
        iops_read  = local.disk_limits.iops_read
        iops_write = local.disk_limits.iops_write
      }
    }
  }

  # One NIC, on the node's agent VNet. The Proxmox firewall flag is on, because a clone takes it over and the relay
  # provider starts no VM without it; the image-build Job adds the VM's firewall options and its one rule. The flag puts
  # the NIC behind a bridge of its own, fwbr<vmid>i0, which the host's nftables table names. The datacenter firewall is
  # off in the first version, so that table alone filters (docs/runbooks/relay-agent-outer-filter.md).
  # `false` here would be written over the Job's `net0` by the next plan: this attribute is not ignored below.
  network_device {
    bridge   = data.proxmox_sdn_vnet.agent.id
    model    = "virtio"
    firewall = true
  }

  # The cloud-init drive. The user-data is the seed the host tier wrote on the node; nothing secret is in it,
  # and this module passes no key, password or token to the guest. The address is a lease of the VNet.
  initialization {
    datastore_id      = var.vm_datastore_id
    user_data_file_id = local.seed_file_id

    ip_config {
      ipv4 {
        address = "dhcp"
      }
    }
  }

  operating_system {
    type = "l26"
  }

  lifecycle {
    # What the image-build Job owns after the create: it starts the VM, removes the cloud-init drive and the release's
    # disk, converts the VM to the template and writes the name and the description (the image digest). It also sets
    # `reboot: 0` and the VM's firewall options and rule, for which this resource has no attribute.
    ignore_changes = [
      template,
      started,
      description,
      name,
      initialization,
      disk,
    ]

    replace_triggered_by = [terraform_data.image_inputs, terraform_data.disk_sizes]

    # Stated here too, and not only on the guard.
    precondition {
      condition     = local.agrees
      error_message = "Not what identity.yaml records: ${join(", ", local.disagree)}."
    }
  }

  depends_on = [terraform_data.guard]
}
