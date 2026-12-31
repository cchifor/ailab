# ---- Proxmox connection (root@pam password; see .env NODE_ROOT_PASSWORD, same as retired ai-lxc) ----
variable "pve_endpoint" { type = string }
variable "pve_username" {
  type    = string
  default = "root@pam"
}
variable "pve_password" {
  type      = string
  sensitive = true
}
variable "pve_insecure" {
  type    = bool
  default = true
}
variable "pve_ssh_username" {
  type    = string
  default = "root"
}
variable "pve_ssh_key_path" {
  type    = string
  default = "~/.ssh/id_ed25519"
}

# ---- Network: Infra (VLAN 2, 192.168.2.0/24) since the C2 move on 2026-12-30 (docs/runbooks/infra-zone-move.md) ----
variable "gateway" {
  type    = string
  default = "192.168.2.1"
}
# The CT's VLAN on vmbr0 (net0 tag=2). Was untagged Home (192.168.0.36) until the C2 move.
variable "vlan_id" {
  type    = number
  default = 2
}
variable "network_prefix" {
  type    = number
  default = 24
}
variable "bridge" {
  type    = string
  default = "vmbr0"
}
variable "dns_domain" {
  type    = string
  default = "lan"
}
variable "nameservers" {
  type    = list(string)
  default = ["1.1.1.1", "9.9.9.9"]
}

# ---- LXC sizing ----
# Zot is tiny (a single Go binary). 2 vCPU / 2 GiB is ample; bump if many concurrent pushes.
variable "lxc_cores" {
  type    = number
  default = 2
}
variable "lxc_memory_mib" {
  type    = number
  default = 2048
}
variable "lxc_rootfs_datastore" {
  type    = string
  default = "local-lvm"
}
variable "lxc_rootfs_gb" {
  description = "Root filesystem size (GiB). Registry image data lives on the separate mp0 data disk, not here."
  type        = number
  default     = 16
}

# Registry image store -> mounted at /var/lib/registry (mp0). An ALLOCATED volume (not a bind
# mount), so it grows online later with `pct resize <vmid> mp0 +NG` or by bumping this + tofu apply
# (grow-only; the pool must have free space).
# Bumped 64 -> 192 GiB: at 64 GiB the store filled (no retention pre-fix), 100% full → blob writes
# failed (`blob upload unknown` / `provided digest did not match`) while reads still served, which
# reds cchifor/platform CI builds. 192 GiB gives headroom alongside the new storage.retention
# policy (config.json.j2). Applied live then via `pct resize` on the old CT 5004; this keeps tofu in sync.
variable "data_datastore" {
  type    = string
  default = "local-lvm"
}
variable "data_gb" {
  type = number
  # 256 -> 384 for the 2026-09-13 registry-full incident (platform build 32171).
  # 384 -> 480 for the 2026-11-28 registry-full incident: the strive retention hold
  # (ansible/group_vars/registry.yml) keeps every tag, strive/** was 279 GiB of the 358 GiB used,
  # and pushes failed with `blob upload unknown`. Grown live with `pct resize 5005 mp0 480G`
  # (ai-node3); 480 keeps the node3 thin pool's allocations (1740 GiB) inside its 1754 GiB.
  # CEILING: this was the LAST grow that fits. Only 14 GiB of the node3 pool is unallocated, so do
  # NOT pct resize mp0 again: a further grow needs a pool expansion or a guest moved off ai-node3
  # first. The fix for a full registry is retention, not size: the global dryRun has been off since
  # 2026-11-29 (#2100), and the strive/** keep-every-tag hold in ansible/group_vars/registry.yml is the
  # owner's call (docs/runbooks/registry-cache.md).
  # Grow mp0 online with the documented pct resize path; preserve all retained images.
  # Once actual size and effective data_gb agree, the later plan should not resize it.
  # Stop on a shrink plan and inspect existing state and variable overrides.
  default = 480
  validation {
    # Exactly the live 480 GiB until the ai-node3 pool changes: a smaller value plans a shrink, and a
    # larger one overcommits the pool (the CEILING above). A future grow edits this block on purpose.
    condition     = var.data_gb == 480
    error_message = "data_gb must be 480: mp0 is 480 GiB live (2026-11-28). Smaller plans a shrink; larger overcommits the ai-node3 thin pool (expand the pool first, then change this validation)."
  }
}

# ---- Debian 13 LXC template (matches retired ai-lxc). Distinct file_name so a destroy here never deletes
#      the retired ai-lxc module's shared template out from under it. ----
variable "template_datastore" {
  description = "Datastore for the LXC template. qnap-nfs is shared + content-typed for vztmpl."
  type        = string
  default     = "qnap-nfs"
}
variable "template_download_node" {
  type    = string
  default = "ai-node1"
}
variable "lxc_template_url" {
  type    = string
  default = "http://download.proxmox.com/images/system/debian-13-standard_13.1-2_amd64.tar.zst"
}
variable "lxc_template_file" {
  description = "Distinct from ai-lxc's file_name (registry- prefix) so module destroys don't collide on the shared datastore."
  type        = string
  default     = "registry-debian-13-standard_13.1-2_amd64.tar.zst"
}

# cloud-init style SSH key so Ansible can reach the CT (the same key tofu uses elsewhere).
variable "ssh_public_key" {
  description = "Public key injected into the CT root account for Ansible access."
  type        = string
}

# The registry CT on ai-node3 (since the zot move, 2026-11-21): vmid 5005 (5001-5003 are the retired ai-lxc module's range;
# 5004, the old registry on ai-node1, was destroyed 2026-11-22). IP .36 (registry.chifor.me): 192.168.2.36 on Infra since
# the C2 move (2026-12-30); 192.168.0.36 on Home before it.
variable "registry_lxc_n3" {
  type = object({
    node_name = string
    vm_id     = number
    ip        = string
    hostname  = string
  })
  default = {
    node_name = "ai-node3"
    vm_id     = 5005
    ip        = "192.168.2.36"
    hostname  = "registry"
  }
}
