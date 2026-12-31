# Every site value is a variable WITHOUT a value here, and none comes from a tfvars file. The applier's
# Terraform object supplies them (kubernetes/apps/relay-agent-iac/vm/terraform-pool.yaml):
#   - the token from the Secret the applier reads from OpenBao;
#   - `template_vmid` and `image_digest` from the ConfigMap the image-build Job publishes once it has verified
#     a template (relay-agent-vm-image), so this module cannot plan before a verified template exists;
#   - the rest from the reviewed site values.
#
# The values that also decide what the owner bootstrap granted rights on - the node, the pool, the template
# VMID, the storage id, the VMID band - are compared with ../relay-agent-identity/identity.yaml by the
# preconditions of main.tf: a variable that disagrees with the reviewed data, or a null there, refuses to plan.
#
# No variable has a value here.

# ---- the credential ---------------------------------------------------------------------------------------------

variable "pve_endpoint" {
  description = "Proxmox API endpoint, for example https://<host>:8006/."
  type        = string
}

variable "pve_api_token" {
  description = "T-vm, the applier's VM token: '<user>@<realm>!<id>=<secret>'. From the applier's environment; never a CI secret, never in a file."
  type        = string
  sensitive   = true
}

variable "pve_insecure" {
  description = "Always false: the certificate of the Proxmox API is verified, the runner has the hosts' CA."
  type        = bool

  validation {
    condition     = var.pve_insecure == false
    error_message = "pve_insecure must be false: the certificate of the Proxmox API is always verified."
  }
}

# ---- where (each must equal identity.yaml) ----------------------------------------------------------------------

variable "node_name" {
  description = "The node of the template and of the test VM. Must equal `node` of identity.yaml."
  type        = string
}

variable "pool_id" {
  description = "The pool the test VM is created in. Must equal pools.build of identity.yaml: T-vm may read a guest file there and nowhere else, and a test VM holds no secret. Never the agent pool."
  type        = string
}

variable "vm_datastore_id" {
  description = "Storage of the test VM's workspace disk. Must equal storage.vm_disk of identity.yaml."
  type        = string
}

# ---- the verified template (from the image-build Job's ConfigMap) -----------------------------------------------

variable "template_vmid" {
  description = "VMID of the verified template, as the image-build Job published it. Must equal vmid.template of identity.yaml."
  type        = number
}

variable "image_digest" {
  description = "SHA-256 the image-build Job recorded for the template, lower-case hex. The template's description must carry the line `relay-image-digest=<this value>`."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.image_digest))
    error_message = "image_digest must be 64 lower-case hex characters."
  }
}

# ---- the one test VM (R0 and R1) --------------------------------------------------------------------------------

variable "test_vm_enabled" {
  description = "true: the one test VM exists, as a linked clone of the template. false: the next plan destroys it."
  type        = bool
}

variable "test_vm_id" {
  description = "VMID of the test VM. Inside vmid.build_band of identity.yaml."
  type        = number
}

variable "workspace_disk_gb" {
  description = "Size in GiB of the test VM's workspace disk (scsi1): test_vm.workspace_disk_gb of site.yaml. An agent VM's is a value of its own there."
  type        = number

  validation {
    condition     = var.workspace_disk_gb >= 1 && floor(var.workspace_disk_gb) == var.workspace_disk_gb
    error_message = "workspace_disk_gb must be a whole number of at least 1."
  }
}
