# The one test VM of R0 and R1: a linked clone of the verified template, with a workspace disk, in the build
# pool. VM-per-agent provider, relay issue 1051; releases.md R0 and R1.
#
# DRAFT. Nothing here has been planned or applied. It is applied by the in-cluster applier with T-vm, from
# merged main only, after ../relay-agent-template and after the image-build Job has published a verified
# template (template_vmid and image_digest come from its ConfigMap).
#
# What this module does, all through the API:
#   - reads the template and REFUSES unless it is a template whose description carries the digest the Job
#     recorded. A VM that was never verified, or was rebuilt since, is not cloned;
#   - while test_vm_enabled is true, holds one stopped linked clone of it with a workspace disk on scsi1.
#     R0: the parity-probe Job starts it, delivers the probe through the guest agent and reads the result.
#     R1: the gate Job uses it as the substrate. A commit that sets test_vm_enabled false destroys it.
#
# What it does NOT do:
#   - start the VM or wait for a guest: OpenTofu never blocks on a guest here, the Jobs do;
#   - create an agent VM. Agent VMs are created by the Relay provider with its own token, in the agent pool;
#   - create a pool, a user, a token, a role or an ACL: the one-time owner bootstrap.
#
# TO VERIFY ON THE FIRST PLAN (each fails closed, with a 403 or a provider error):
#   - that the clone call names the pool, so that VM.Allocate on /pool/<build pool> is enough;
#   - that a pool ACL without propagation reaches the template and the clone as members;
#   - that a linked clone of a template on the node's thin pool needs no other storage privilege than
#     Datastore.AllocateSpace.

locals {
  identity = yamldecode(file("${path.module}/../relay-agent-identity/identity.yaml"))

  # What one disk may do: a VM must not fill or heat the one NVMe the node's other guests use too.
  disk_limits = local.identity.capacity.disk_limits

  # What the owner bootstrap granted T-vm its rights on, from the reviewed data at the commit being planned.
  # A null is a decision not recorded yet. Each variable must equal its row; a null equals nothing.
  granted = {
    node_name       = try(local.identity.node, null)
    pool_id         = try(local.identity.pools.build, null)
    template_vmid   = try(local.identity.vmid.template, null)
    vm_datastore_id = try(local.identity.storage.vm_disk, null)
  }
  stated = {
    node_name       = var.node_name
    pool_id         = var.pool_id
    template_vmid   = var.template_vmid
    vm_datastore_id = var.vm_datastore_id
  }
  disagree = sort([
    for name, value in local.granted : name
    if value == null || try(tostring(value) != tostring(local.stated[name]), true)
  ])
  agrees = length(local.disagree) == 0

  build_band = try(local.identity.vmid.build_band, null)
  in_band = try(
    floor(var.test_vm_id) == var.test_vm_id &&
    var.test_vm_id >= local.build_band.lower && var.test_vm_id <= local.build_band.upper,
    false,
  )

  digest_tag = "relay-image-digest=${var.image_digest}"
}

# The refusals. No Proxmox resource: it can be planned with the built-in provider alone.
resource "terraform_data" "guard" {
  input = var.test_vm_enabled

  lifecycle {
    precondition {
      condition     = try(local.identity.version, null) == 1
      error_message = "identity.yaml: this module reads version 1."
    }

    precondition {
      condition     = local.agrees
      error_message = "These variables are not what identity.yaml records, or identity.yaml still has a null there: ${join(", ", local.disagree)}. The owner bootstrap granted T-vm nothing elsewhere. Run `python3 scripts/relay_agent_identity.py check --complete`."
    }

    precondition {
      condition     = var.pool_id != try(local.identity.pools.agent, null)
      error_message = "The test VM is never in the agent pool, where T-vm holds no guest file read."
    }

    precondition {
      condition     = local.in_band
      error_message = "test_vm_id is outside vmid.build_band of identity.yaml, or the band is still null."
    }
  }
}

# The template as Proxmox holds it. Read at plan time (it depends on no resource), so a plan fails here while
# no verified template exists.
data "proxmox_vm" "template" {
  node_name = var.node_name
  id        = var.template_vmid

  lifecycle {
    precondition {
      condition     = local.agrees
      error_message = "Not what identity.yaml records: ${join(", ", local.disagree)}. The image-build Job's ConfigMap may be from another template."
    }

    postcondition {
      condition     = self.template == true
      error_message = "The VM at template_vmid is not a template. The image-build Job converts it only after it has verified the build."
    }

    postcondition {
      condition = contains(
        [for line in split("\n", self.description == null ? "" : self.description) : trimspace(line)],
        local.digest_tag,
      )
      error_message = "The template's description does not carry `relay-image-digest=<image_digest>`. Either it was rebuilt since the Job published the digest, or it is not the verified template."
    }
  }
}

# Replaced whenever the verified template changes; the test VM is replaced with it.
resource "terraform_data" "template" {
  triggers_replace = sha256(jsonencode({
    template_vmid = var.template_vmid
    image_digest  = var.image_digest
  }))

  depends_on = [terraform_data.guard]
}

resource "proxmox_virtual_environment_vm" "test" {
  count = var.test_vm_enabled ? 1 : 0

  name        = "relay-agent-vm-test"
  description = "relay-agent-vm R0/R1 test VM. Holds no secret. ${local.digest_tag}"

  node_name = var.node_name
  vm_id     = var.test_vm_id
  pool_id   = var.pool_id

  # A linked clone: the root disk is a thin snapshot of the template's, as an agent VM's is.
  clone {
    vm_id = data.proxmox_vm.template.id
    full  = false
  }

  # Never started here: the probe Job and the gate Job start and stop it.
  started = false
  on_boot = false

  # The template's guest agent option, stated, with a short wait on a refresh.
  agent {
    enabled = true
    timeout = "1m"
  }

  stop_on_destroy  = true
  purge_on_destroy = false

  # Workspace disk (scsi1): blank. scsi0, the NIC on the agent VNet and the hardware come with the clone.
  disk {
    datastore_id = var.vm_datastore_id
    interface    = "scsi1"
    size         = var.workspace_disk_gb
    iothread     = true
    discard      = "on"

    speed {
      read       = local.disk_limits.read
      write      = local.disk_limits.write
      iops_read  = local.disk_limits.iops_read
      iops_write = local.disk_limits.iops_write
    }
  }

  lifecycle {
    # The Job writes a deadline and the word for a drill into the description while the VM runs. Another image digest makes
    # another VM (below), so nothing else in it can change.
    ignore_changes = [started, description]

    replace_triggered_by = [terraform_data.template]

    # Stated here too, and not only on the guard.
    precondition {
      condition     = local.agrees && local.in_band
      error_message = "Not what identity.yaml records: ${join(", ", local.disagree)}; or test_vm_id is outside vmid.build_band."
    }
  }

  depends_on = [terraform_data.guard]
}
