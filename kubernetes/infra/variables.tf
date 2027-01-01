# ---- Proxmox connection (same token as the storage layer works) ----
variable "pve_endpoint" { type = string }
variable "pve_api_token" {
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

# ---- Talos / Kubernetes versions ----
# talos_version = the RUNNING Talos (images; future installs). Upgraded live 2026-10-09 with
# scripts/talos-upgrade-node.sh (1.11.2 -> 1.11.6 -> 1.12.12 -> 1.13.11 -> 1.14.2); kubernetes_version
# via `talosctl upgrade-k8s` (1.31.4 -> 1.32.13 -> 1.33.13).
variable "talos_version" {
  type    = string
  default = "v1.14.2"
}
variable "kubernetes_version" {
  type    = string
  default = "v1.35.9" # live since the 2026-10-09 hop (upgrade-k8s + per-node kubelet roll); bump right after every hop
}
variable "talos_config_contract" {
  # The Talos version the machine CONFIG (and talos_machine_secrets) is generated for - NOT the
  # running Talos. Pinned to the value already in state: a different contract regenerates the config
  # with that release's defaults (1.14 adds SecurityProfileConfig workloadIsolation -> sandboxd), and
  # a LOWER one (e.g. "v1.11" = v1.11.0) makes talos_machine_secrets replace the cluster PKI.
  # Moving it is a dated, reviewed migration of its own (plans/2026-10-08-talos-upgrade-program-plan.md, P8).
  type    = string
  default = "v1.11.2"
  validation {
    # Identical in infra and agent-nodes (and in talos_machine_secrets state): a drifted copy
    # would render a different config schema for that pool. Move both together, by plan.
    condition     = var.talos_config_contract == "v1.11.2"
    error_message = "talos_config_contract must stay v1.11.2 (the contract in state); moving it is a reviewed migration - see docs/runbooks/talos-upgrade.md."
  }
}

# ---- Cluster networking ----
variable "cluster_name" {
  type    = string
  default = "ai"
}
variable "cluster_vip" {
  description = "Shared control-plane VIP (k8s API endpoint)"
  type        = string
  # The Infra VLAN's API VIP since C2 S5 (2026-12-30). The service-account issuer and the API audiences stay the
  # former string https://192.168.0.40:6443 (machine-config/controlplane.yaml.tftpl, apiServer.extraArgs). Keep it
  # equal to agent-nodes/variables.tf's cluster_vip: the workers' cluster endpoint is built from that one.
  default     = "192.168.2.40"
}
variable "gateway" {
  type    = string
  default = "192.168.0.1"
}
variable "network_prefix" {
  type    = number
  default = 24
}
variable "bridge" {
  type    = string
  default = "vmbr0"
}
variable "nameservers" {
  type    = list(string)
  default = ["1.1.1.1", "9.9.9.9"]
}

# ---- Storage for VM disks / images ----
variable "vm_datastore" {
  description = "Proxmox datastore for the Talos CP VMs' boot disk (scsi0)"
  type        = string
  # qnap-nfs since 2026-11-20 (ADR 0043). The three disks were moved LIVE, off the worn local NVMe, with
  # `qm disk move <vmid> scsi0 qnap-nfs --format raw --delete 1` (cp1 07:27-07:37Z, cp2 14:07-14:16Z,
  # cp3 14:17-14:26Z). This default records where the disks are: the provider reads the live datastore,
  # so `tofu plan` shows no diff. Never change it to MOVE a disk. When it differs from the live datastore,
  # bpg 0.123.1 plans an in-place `disk.datastore_id` update on all three CPs at once: a move nobody here
  # has tested, and bpg issue #1256 reports a VM recreated instead. Move with `qm disk move` first, one CP
  # at a time, then set this to match. Rollback: `qm disk move <vmid> scsi0 local-lvm --delete 1`, live,
  # then "local-lvm" here.
  default = "qnap-nfs"
}
variable "cloudinit_datastore" {
  description = "Proxmox datastore for the Talos CP VMs' cloud-init drive (ide2)"
  type        = string
  # Still local-lvm: the 2026-11-20 move covered scsi0 only. PVE regenerates this drive's image on every
  # start that is not a migration, so a CP start needs this datastore writable (ADR 0043). `initialization`
  # is in the VMs' ignore_changes, so changing the value here only matters when a CP VM is created.
  default = "local-lvm"
}
variable "image_datastore" {
  description = "Proxmox datastore that holds the downloaded Talos image"
  type        = string
  default     = "local"
}

# ---- Control-plane VM definitions (one per physical host) ----
variable "control_planes" {
  description = "Talos control-plane VMs (one per Proxmox host)"
  type = map(object({
    host_node    = string # Proxmox node name (pvesh)
    vm_id        = number
    ip           = string
    host_ip      = string # the Proxmox host's vmbr0 IP — next-hop for the TB storage route (WS2)
    storage_tier = string # "thunderbolt" | "ethernet" — node label so fast-storage workloads prefer TB nodes (WS2)
    cores        = number
    memory       = number # MiB
    disk_gb      = number
    # The C2 move to the Infra VLAN (docs/runbooks/infra-zone-move.md), one CP at a time. Every field below
    # left out = the untagged Home LAN: the module-wide gateway / network_prefix / cluster_vip, the
    # edge VIP from kubernetes/edge/lan-hosts.json (the Infra one, 192.168.2.51, since the cutover), zone
    # "home". Since S4 every CP sets them all.
    # - vlan_id: the 802.1Q tag on the VM's NIC (vms.tf network_device). bpg reads an untagged NIC back as
    #   0, which is what state holds; an unset value is that 0.
    # - gateway / network_prefix: LIVE, like agent-nodes': they render into the node's machine config.
    #   host_ip must stay on-link from the node's subnet, or the storage /32 route breaks.
    # - vip: this CP's Talos VIP. A moved CP campaigns for the VIP of ITS subnet (192.168.2.40) while
    #   the Home CPs keep 192.168.0.40: the election is keyed by the address (Talos vip.go), so both are
    #   held at once. It does NOT change cluster_endpoint, which stays var.cluster_vip (the SA issuer and
    #   audiences are pinned apart from it since S5: controlplane.yaml.tftpl).
    # - edge_vip: the edge VIP this node's pods reach the cluster_access hosts at (extraHostEntries).
    # - net_zone: the node label ailab.io/net-zone. The MetalLB L2 advertisements select by it, so a CP
    #   only ever answers ARP for the edge VIP of the subnet it is on.
    vlan_id        = optional(number)
    gateway        = optional(string)
    network_prefix = optional(number)
    vip            = optional(string)
    edge_vip       = optional(string)
    net_zone       = optional(string, "home")
  }))
  validation {
    condition     = alltrue([for v in values(var.control_planes) : coalesce(v.vlan_id, 1) >= 1 && coalesce(v.vlan_id, 1) <= 4094])
    error_message = "control_planes[*].vlan_id must be 1-4094, or omitted for the untagged Home LAN."
  }
  validation {
    # The module-wide gateway and prefix are the untagged Home LAN's: a tagged CP spells out its own.
    condition     = alltrue([for v in values(var.control_planes) : v.vlan_id == null || (v.gateway != null && v.network_prefix != null && v.vip != null)])
    error_message = "control_planes[*] with a vlan_id must also set gateway, network_prefix and vip."
  }
  validation {
    condition     = alltrue([for v in values(var.control_planes) : contains(["home", "infra"], v.net_zone)])
    error_message = "control_planes[*].net_zone must be \"home\" or \"infra\"."
  }
  validation {
    # The zone follows the placement: untagged = Home, VLAN 2 = Infra (docs/network-plan.md). A CP lives on
    # nothing else, so a moved CP cannot keep the Home label (which would keep it in the Home MetalLB
    # advertisement), and a Home CP cannot carry the Infra one.
    condition     = alltrue([for v in values(var.control_planes) : v.vlan_id == null ? v.net_zone == "home" : (v.vlan_id == 2 && v.net_zone == "infra")])
    error_message = "control_planes[*]: untagged means net_zone \"home\"; vlan_id 2 (Infra) means net_zone \"infra\". No other vlan_id."
  }
  validation {
    # Dotted quad, each octet 0-255 (the regex alone let 999.1.1.1 through; cidrhost refuses it).
    condition = alltrue([for v in values(var.control_planes) : alltrue([
      for a in compact([v.ip, v.host_ip, v.gateway, v.vip, v.edge_vip]) :
      can(regex("^([0-9]{1,3}[.]){3}[0-9]{1,3}$", a)) && can(cidrhost("${a}/32", 0))
    ])])
    error_message = "control_planes[*].ip, host_ip, gateway, vip and edge_vip must be IPv4 addresses."
  }
  validation {
    # A moved CP names its own subnet's addresses: the Infra edge VIP (its pods cannot reach the Home one:
    # no rule lets Infra reach 192.168.0.51), and the gateway, its VIP and the host's next-hop on-link.
    # The checks run only where the address fields are valid (the rule above reports the rest).
    condition = alltrue([for v in values(var.control_planes) : v.vlan_id == null || (
      v.edge_vip != null && v.network_prefix != null && v.gateway != null && v.vip != null &&
      alltrue([for a in [v.ip, v.host_ip, v.gateway, v.vip, coalesce(v.edge_vip, v.ip)] : can(cidrhost("${a}/32", 0))]) &&
      alltrue([for a in [v.host_ip, v.gateway, v.vip, coalesce(v.edge_vip, v.ip)] :
        try(cidrhost("${a}/${v.network_prefix}", 0) == cidrhost("${v.ip}/${v.network_prefix}", 0), false)
      ])
    )])
    error_message = "control_planes[*] with a vlan_id must set edge_vip (the edge VIP of its subnet, 192.168.2.51 on Infra), and its host_ip, gateway, vip and edge_vip must be inside its own subnet (ip/network_prefix)."
  }
  validation {
    condition     = alltrue([for v in values(var.control_planes) : v.network_prefix == null || (coalesce(v.network_prefix, 24) >= 16 && coalesce(v.network_prefix, 24) <= 30)])
    error_message = "control_planes[*].network_prefix must be 16-30."
  }
  # Per-node memory (MiB). cp2 32->24 / cp3 32->28 GiB (2026-07-02), then cp1 32->24 GiB (2026-07-03),
  # all downsized to free host RAM for the co-located dev-worker VMs (which OOM-thrashed at their 2 GiB
  # balloon floor under host oversubscription; node1 needed the same once its dev-worker floor was
  # raised to 8 GiB, leaving node1 at ~5.6 GiB swap). Safe: measured CP working set is only ~8-10 GiB
  # (24h peak <=10.4 GiB; the ~20-24 GiB `qm` "used" is mostly reclaimable guest page cache). cp3 stayed
  # 28 (node3 is lighter: 1 runner, no registry LXC) until the 2026-10-09 resize below made all three
  # equal. Talos has no memory hotplug, so a change reboots
  # the VM — roll ONE node at a time (3-CP HA tolerates one down), graceful-stop via `talosctl shutdown`
  # (ACPI/`qm shutdown` does NOT stop Talos), and verify `talosctl etcd status` 3/3 in-sync between nodes.
  # See docs/runbooks/ai-host-setup.md.
  #
  # cores 8 -> 10 and memory -> 32 GiB on all three (2026-10-09, applied live with `talosctl shutdown`,
  # `qm set`, `qm start`, one CP at a time during the Talos 1.11.6 roll; this default records it).
  # The working set is still ~8-10 GiB; the binding constraint is pod REQUESTS. The 3 CPs requested
  # ~15.7 CPU / 51 Gi, while any two allocated only 14 CPU / ~44 Gi, so draining one CP did not fit
  # (cp2's drain needed 5.2 CPU / 17 Gi into 4.4 / 13 free). Each CP now allocates 9 CPU / 27.8 Gi.
  # Host-RAM check and the per-node record: plans/2026-10-08-talos-upgrade-program-plan.md (ledger).
  # Re-check node1/node2 memory pressure (the dev-worker floors above) if host load grows.
  #
  # disk_gb 40 -> 80 (2026-09-27). /var (EPHEMERAL) was 38.6 GB with 20-27 GB of container images
  # per CP; cp2/cp3 dipped below the kubelet's ~3.86 GB eviction threshold in the week before
  # (DiskPressure), and 13 velero pods were evicted from cp1. local-lvm is thin with 0.57-1.28 TB
  # free per host. Growing is one-way (a disk cannot shrink). Talos grows EPHEMERAL into the new
  # space at BOOT, so the resize only lands after a reboot: roll one CP at a time — talosctl
  # shutdown, `tofu apply -target='proxmox_virtual_environment_vm.cp["cpN"]'` (NOT the machine
  # config resource first: it depends on ALL three VMs, so targeting it pulls every pending resize
  # in), start, then check `talosctl get volumestatus EPHEMERAL` and etcd 3/3.
  default = {
    cp1 = { host_node = "ai-node1", vm_id = 4001, ip = "192.168.2.41", host_ip = "192.168.2.2", storage_tier = "thunderbolt", cores = 10, memory = 32768, disk_gb = 80, vlan_id = 2, gateway = "192.168.2.1", network_prefix = 24, vip = "192.168.2.40", edge_vip = "192.168.2.51", net_zone = "infra" } # C2 S4, 2026-12-30
    cp2 = { host_node = "ai-node2", vm_id = 4002, ip = "192.168.2.42", host_ip = "192.168.2.3", storage_tier = "thunderbolt", cores = 10, memory = 32768, disk_gb = 80, vlan_id = 2, gateway = "192.168.2.1", network_prefix = 24, vip = "192.168.2.40", edge_vip = "192.168.2.51", net_zone = "infra" } # C2 S2, 2026-12-30
    cp3 = { host_node = "ai-node3", vm_id = 4003, ip = "192.168.2.43", host_ip = "192.168.2.4", storage_tier = "ethernet", cores = 10, memory = 32768, disk_gb = 80, vlan_id = 2, gateway = "192.168.2.1", network_prefix = 24, vip = "192.168.2.40", edge_vip = "192.168.2.51", net_zone = "infra" } # C2 S3, 2026-12-30
  }
}

# C2 (docs/runbooks/infra-zone-move.md): BOTH address sets of the CPs, Home and Infra, ADDED to the etcd ingress
# allow-list beside control_planes[*].ip (talos.tf local.etcd_peer_ips) before the first move. The moved CP and
# the two still on Home then accept each other's etcd peer and client traffic in the mixed state, a CP can
# rejoin on either address (the recovery ladder's rung iv), and moving one CP (its ip in control_planes)
# renders the same list on the other two. Drop the three Home addresses in the cleanup change, after the last
# CP has moved.
variable "etcd_peer_extra_ips" {
  type = list(string)
  default = [
    "192.168.0.41", "192.168.0.42", "192.168.0.43",
    "192.168.2.41", "192.168.2.42", "192.168.2.43",
  ]
  validation {
    condition     = alltrue([for a in var.etcd_peer_extra_ips : can(regex("^([0-9]{1,3}[.]){3}[0-9]{1,3}$", a)) && can(cidrhost("${a}/32", 0))])
    error_message = "etcd_peer_extra_ips must be IPv4 addresses."
  }
}

# C2: the IP SANs of the API server and Talos API certificates (cluster.apiServer.certSANs and
# machine.certSANs). Talos adds each node's own addresses and the endpoint host by itself; this list adds
# both API VIPs and every CP address of both subnets, so a client reaches any CP and either VIP with a
# valid certificate in the mixed state. Applying a change reissues the API server certificate and restarts
# kube-apiserver on that CP (a static pod, no reboot): roll it one CP at a time with etcd 3/3 between.
variable "api_cert_sans" {
  type = list(string)
  default = [
    "192.168.0.40", "192.168.2.40",
    "192.168.0.41", "192.168.0.42", "192.168.0.43",
    "192.168.2.41", "192.168.2.42", "192.168.2.43",
  ]
  validation {
    condition     = alltrue([for a in var.api_cert_sans : can(regex("^([0-9]{1,3}[.]){3}[0-9]{1,3}$", a)) && can(cidrhost("${a}/32", 0))])
    error_message = "api_cert_sans must be IPv4 addresses."
  }
}

# WS2 (Thunderbolt CSI): the QNAP storage service IP on the TB/storage fabric. Each VM reaches it via
# a /32 route through its own Proxmox host (host_ip), which forwards + SNATs over Thunderbolt. The
# route is harmless until CSI is cut over to this IP (deferred). See docs/decisions/0011 + the runbook.
variable "storage_service_ip" {
  type    = string
  default = "10.55.0.254"
}

# Talos system extensions baked into the image (VMs; AI/GPU is a separate LXC, not here)
variable "talos_extensions" {
  type    = list(string)
  default = ["siderolabs/qemu-guest-agent", "siderolabs/iscsi-tools", "siderolabs/util-linux-tools"]
}
