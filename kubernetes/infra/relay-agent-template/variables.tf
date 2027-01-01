# Every site value is a variable WITHOUT a value here, and none comes from a tfvars file. The applier's
# Terraform object supplies them (kubernetes/apps/relay-agent-iac/vm/terraform-template.yaml, from the reviewed
# site values), and the token comes from the Secret the applier reads from OpenBao.
#
# The values that also decide what the owner bootstrap granted rights on - the node, the build pool, the
# template VMID, the two storage ids - are compared with ../relay-agent-identity/identity.yaml by the
# preconditions of main.tf: a variable that disagrees with the reviewed data, or a null there, refuses to plan.
# Nothing outside Git can point this module at another pool or storage.
#
# The one variable with a value is `cache_disk_gb`, whose null means "no cache disk" (releases.md moves the
# cache disk to R3).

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
  description = "The node the image is imported on and the build VM is created on. Must equal `node` of identity.yaml."
  type        = string
}

variable "build_pool_id" {
  description = "The pool of the build VM and of the template it becomes. Must equal pools.build of identity.yaml; never the agent pool."
  type        = string
}

variable "template_vmid" {
  description = "VMID of the build VM, which the image-build Job converts to the template. Must equal vmid.template of identity.yaml."
  type        = number
}

variable "vm_datastore_id" {
  description = "Storage of the root disk and of the cloud-init drive. Must equal storage.vm_disk of identity.yaml."
  type        = string
}

variable "image_datastore_id" {
  description = "Directory storage with `import` and `snippets` content: the cloud image is downloaded to it and the build seed is read from it. Must equal storage.image of identity.yaml."
  type        = string
}

# ---- the image inputs (a change of image_sha256, source_commit, seed_version or apt_snapshot replaces the build VM) ----

variable "image_url" {
  description = "The Ubuntu 24.04 cloud image, at a dated release URL (not a `current` alias, whose content changes)."
  type        = string

  validation {
    condition     = can(regex("^https://[^/@[:space:]]+/[^[:space:]]+$", var.image_url))
    error_message = "image_url must be an https:// URL with no credential in it."
  }
}

variable "image_sha256" {
  description = "SHA-256 of the file at image_url, lower-case hex. Proxmox refuses the download when it differs."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.image_sha256))
    error_message = "image_sha256 must be 64 lower-case hex characters."
  }
}

variable "image_file_name" {
  description = "Name of the imported file on image_datastore_id. Ends in .qcow2: `import` content is typed by extension, and the Ubuntu file is a qcow2 named .img."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]*\\.qcow2$", var.image_file_name))
    error_message = "image_file_name must be a plain file name ending in .qcow2."
  }
}

variable "apt_snapshot" {
  description = "The state of Ubuntu's archives that the build brings the packages of the image to: a UTC time of snapshot.ubuntu.com, for example 20261224T000000Z, or `none` for the packages that the Ubuntu image has. A change replaces the build VM."
  type        = string

  validation {
    condition     = can(regex("^(none|[0-9]{8}T[0-9]{6}Z)$", var.apt_snapshot))
    error_message = "apt_snapshot must be `none` or a UTC time in the form 20261224T000000Z."
  }
}

variable "source_commit" {
  description = "The ailab commit the build VM checks out and builds from: the commit of the signed release tag the host tier verified when it wrote the seed."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.source_commit))
    error_message = "source_commit must be a full 40-character commit id."
  }
}

variable "seed_file_name" {
  description = "File name of the build seed (cloud-init user-data) under snippets/ on image_datastore_id. The host tier writes it on the node; this module only names it."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]*\\.ya?ml$", var.seed_file_name))
    error_message = "seed_file_name must be a plain .yaml or .yml file name."
  }
}

variable "seed_version" {
  description = "Version of the build seed the host tier wrote. A change replaces the build VM."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", var.seed_version))
    error_message = "seed_version must be 1 to 64 characters of letters, digits, dot, underscore and dash."
  }
}

# ---- the profile (`default` of the relay plan, A4 "Resource profiles": 4 vCPU, 8 GiB, 40 GiB root) -------------

variable "cores" {
  description = "vCPUs of the template."
  type        = number

  validation {
    condition     = var.cores >= 1 && var.cores <= 64 && floor(var.cores) == var.cores
    error_message = "cores must be a whole number from 1 to 64."
  }
}

variable "memory_mib" {
  description = "Memory of the template in MiB."
  type        = number

  validation {
    condition     = var.memory_mib >= 2048 && floor(var.memory_mib) == var.memory_mib
    error_message = "memory_mib must be a whole number of at least 2048."
  }
}

variable "root_disk_gb" {
  description = "Size of the root disk in GiB."
  type        = number

  validation {
    condition     = var.root_disk_gb >= 10 && floor(var.root_disk_gb) == var.root_disk_gb
    error_message = "root_disk_gb must be a whole number of at least 10."
  }
}

# ---- optional ---------------------------------------------------------------------------------------------------

variable "cache_disk_gb" {
  description = "Size in GiB of the cache disk (scsi2, cloned and destroyed with each instance), or null for none. The `default` profile's figure is 30 (relay plan A4); releases.md moves the cache disk to R3."
  type        = number
  default     = null

  validation {
    condition     = var.cache_disk_gb == null ? true : (var.cache_disk_gb >= 1 && floor(var.cache_disk_gb) == var.cache_disk_gb)
    error_message = "cache_disk_gb must be null or a whole number of at least 1."
  }
}

# ---- the switch -------------------------------------------------------------------------------------------------

variable "protection" {
  description = "Proxmox `protection` on the build VM and template. While true it cannot be destroyed or replaced: a rebuild or a teardown is first a commit that sets this false."
  type        = bool
}
