# ---- Proxmox connection (same tofu API token as the Talos infra/ + runners + dev-workers modules) ----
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

# ---- Network (mgmt LAN; matches the Talos + retired ai-lxc + runners + dev-workers modules) ----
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
  description = "Datastore for the agent-node VM disks (per-node local NVMe)."
  type        = string
  default     = "local-lvm"
}
variable "image_datastore" {
  description = <<-EOT
    Datastore that holds the STAGED Talos nocloud image (talos-<ver>-nocloud-amd64.raw). Same as the
    CP module (infra/variables.tf) = `local`, NOT qnap-nfs: the factory image is xz and must be staged
    per node by scripts/stage-talos-image.sh (bpg cannot decompress xz). Stage BEFORE apply.
  EOT
  type        = string
  default     = "local"
}

# ---- Talos / Kubernetes identity — MUST match the LIVE cluster exactly (workers join it) ----
# These mirror infra/variables.tf. A mismatch (wrong version/endpoint) makes the worker fail to join.
# talos_version = the RUNNING Talos (images; future installs). Upgraded live 2026-10-09 with
# scripts/talos-upgrade-node.sh (1.11.2 -> 1.11.6 -> 1.12.12 -> 1.13.11 -> 1.14.2); kubernetes_version
# via `talosctl upgrade-k8s` (1.31.4 -> 1.32.13 -> 1.33.13).
variable "talos_version" {
  type    = string
  default = "v1.14.2"
}
# The relay-worker pool's own Talos version (relay-workers.tf). It may run AHEAD of talos_version, which
# stays what the CPs and agent-node-1..3 run. See docs/runbooks/talos-upgrade.md, "Tofu after an upgrade"
# and "relay-worker-1: v1.14.2 to v1.15.0 (gVisor fix)".
variable "relay_worker_talos_version" {
  description = <<-EOT
    The RUNNING Talos of the relay-worker pool only: it builds that pool's machine.install.image and its
    staged image name. It may run ahead of talos_version. The gVisor fix for the escape chain Xint
    published on 2026-12-08 ships only with Talos v1.15.0 (gVisor 20261207.1); no v1.14.x gvisor
    extension carries it. So relay-worker-1 moved to v1.15.0 alone (scripts/talos-upgrade-node.sh,
    v1.14.2 -> v1.14.9 -> v1.15.0), while the CPs and agent-node-1..3 stay on talos_version.
    Set it to the target only after that node's upgrade has passed its gates, in the same PR that
    records the upgrade. For the v1.15.0 move that is the lift PR (ailab#2700: after gates 1-6, before
    gate 7), a bump in code only. relay-worker-1 ran v1.14.2, then v1.14.9 after hop 1; it runs
    v1.15.0 since the 2026-12-26 hop 2. Staging the v1.15.0 image and the tofu apply follow later,
    from a host with sound memory. Until the v1.15.0 image is staged and sha256-checked on ai-node3
    and the agent-nodes apply has run: do not reset or reinstall relay-worker-1, do not re-create
    vmid 4304, and do not add a relay worker. The reason: the applied machine config still names
    the v1.14.x installer, whose gVisor is the pre-fix 20260831.0.
    The two re-converge in the cluster-wide 1.15 move.
  EOT
  type        = string
  default     = "v1.15.0"
  validation {
    condition     = can(regex("^v\\d+\\.\\d+\\.\\d+$", var.relay_worker_talos_version))
    error_message = "relay_worker_talos_version must be a Talos release tag, vX.Y.Z (e.g. v1.14.2)."
  }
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
variable "cluster_name" {
  type    = string
  default = "ai"
}
variable "cluster_vip" {
  description = "Shared control-plane VIP (k8s API endpoint) the worker registers against."
  type        = string
  # The Infra VLAN's API VIP since C2 S5 (2026-12-30), as kubernetes/infra/variables.tf's cluster_vip. Change
  # both together: talos.tf builds every worker's cluster endpoint from this one.
  default     = "192.168.2.40"
}

# WS2 (Thunderbolt CSI, ADR 0011): the QNAP storage service IP on the TB/storage fabric. Each agent
# node reaches it via a /32 route through its own Proxmox host (host_ip), which forwards + SNATs over
# Thunderbolt (node1/2) / USB→2.5GbE (node3). REQUIRED for agent-node pods to mount the QNAP NFS PVs
# (e.g. the agentforge-sandbox reaper/workspace/staging exports on 10.55.0.254) — without it the mount
# fails "Connection timed out". Mirrors infra/variables.tf. See docs/decisions/0011 + the runbook.
variable "storage_service_ip" {
  type    = string
  default = "10.55.0.254"
}

# ---- Agent-node VM sizing ----
# Dedicated Kata-capable Talos worker pool (AgentForge v2). NO ballooning: the memory floor is fixed
# because Kata microVMs (P2) want a stable RAM reservation. cpu.type=host (main.tf) is REQUIRED so
# nested SVM passes through for /dev/kvm (Kata). P1 ships PLAIN workers (no Kata yet); the sizing is
# already set for the P2 sandbox footprint (~512 MiB–1 GiB per job, see the plan's analyzer note).
variable "agent_node_cores" {
  type    = number
  default = 8
}
variable "agent_node_memory_mib" {
  description = "Dedicated VM memory (MiB). Tune to the per-node host RAM budget (see docs/runbooks/agent-nodes.md + dev-workers.md)."
  type        = number
  default     = 16384
}
variable "agent_node_disk_gb" {
  description = "Root disk (scsi0) size in GiB; imported from the Talos nocloud raw image."
  type        = number
  default     = 60
}

# ---- Talos agent-worker VMs (one per physical host) ----
# Extends the CLAUDE.md inventory: vmid band 4301-4303 (free — CPs 4001-4003, runners 4101-4105,
# dev-workers 4201-4206, AI LXC 5001-5003, registry 5004), IPs .47-.49 (moved off .14-.16 to dodge the
# GHA-runner range conflict — see CLAUDE.md inventory; consecutive, inside the .2-.50 static reserve,
# below the router DHCP pool at .51 — no router change). Placement one-per-node for fault isolation.
# host_ip = that node's Proxmox host vmbr0 IP — the next-hop for the /32 storage-fabric route (WS2/ADR
# 0011), matching control_planes in infra/variables.tf. NOTE: cloud-init/nocloud sets the IP at create
# and lifecycle.ignore_changes=[initialization] means editing `ip` here is DOCUMENTATION ONLY for the
# running VM — but the machine-config route/node_ip templating below DOES consume ip/host_ip, so keep
# them accurate to the live nodes (.47-.49) so a re-apply converges no-op.
variable "agent_nodes" {
  type = map(object({
    node_name = string
    vm_id     = number
    ip        = string
    host_ip   = string # the Proxmox host's vmbr0 IP — next-hop for the TB storage /32 route (WS2/ADR 0011)
    hostname  = string
    # Optional VLAN placement (C1). All three null = today's untagged mgmt LAN, and the plan shows no
    # change. vlan_id: the 802.1Q tag on the VM's NIC (main.tf network_device); bpg 0.127 defaults an
    # unset vlan_id to 0 (= no tag) and reads an untagged NIC back as 0, which is what state holds.
    # gateway / network_prefix: this node's override of var.gateway / var.network_prefix. UNLIKE the
    # Ubuntu VM modules they are LIVE here: besides cloud-init (ignored after create) they render into
    # the node's Talos machine config (talos.tf worker_patches), so a plan shows them and an apply
    # pushes them to the running node, together with a changed ip. host_ip must stay on-link from the
    # new subnet, or the storage /32 route breaks.
    vlan_id        = optional(number)
    gateway        = optional(string)
    network_prefix = optional(number)
    # C2 (docs/runbooks/infra-zone-move.md): edge_vip = the edge VIP this node's pods reach the cluster_access
    # hosts at (extraHostEntries), else the one in kubernetes/edge/lan-hosts.json; net_zone = the node label
    # ailab.io/net-zone, "home" (untagged 192.168.0.0/24) or "infra" (VLAN 2, 192.168.2.0/24). Both LIVE.
    edge_vip = optional(string)
    net_zone = optional(string, "home")
  }))
  validation {
    condition     = alltrue([for v in values(var.agent_nodes) : contains(["home", "infra"], v.net_zone)])
    error_message = "agent_nodes[*].net_zone must be \"home\" or \"infra\"."
  }
  validation {
    # Dotted quad, each octet 0-255 (the regex alone let 999.1.1.1 through; cidrhost refuses it).
    condition = alltrue([for v in values(var.agent_nodes) : alltrue([
      for a in compact([v.ip, v.host_ip, v.gateway, v.edge_vip]) :
      can(regex("^([0-9]{1,3}[.]){3}[0-9]{1,3}$", a)) && can(cidrhost("${a}/32", 0))
    ])])
    error_message = "agent_nodes[*].ip, host_ip, gateway and edge_vip must be IPv4 addresses."
  }
  validation {
    # The zone follows the placement: untagged = Home, VLAN 2 = Infra (docs/network-plan.md). A moved node
    # cannot keep the Home label, and a Home node cannot carry the Infra one.
    condition     = alltrue([for v in values(var.agent_nodes) : v.vlan_id == null ? v.net_zone == "home" : (v.vlan_id == 2 && v.net_zone == "infra")])
    error_message = "agent_nodes[*]: untagged means net_zone \"home\"; vlan_id 2 (Infra) means net_zone \"infra\". No other vlan_id."
  }
  validation {
    # A moved node names its own subnet's addresses: the Infra edge VIP (no rule lets Infra reach
    # 192.168.0.51), and the gateway and the host's next-hop on-link. The checks run only where the address
    # fields are valid (the rule above reports the rest).
    condition = alltrue([for v in values(var.agent_nodes) : v.vlan_id == null || (
      v.edge_vip != null && v.network_prefix != null && v.gateway != null &&
      alltrue([for a in [v.host_ip, v.gateway, coalesce(v.edge_vip, v.ip)] :
        try(cidrhost("${a}/${v.network_prefix}", 0) == cidrhost("${v.ip}/${v.network_prefix}", 0), false)
      ])
    )])
    error_message = "agent_nodes[*] with a vlan_id must set edge_vip (the edge VIP of its subnet, 192.168.2.51 on Infra), and its host_ip, gateway and edge_vip must be inside its own subnet (ip/network_prefix)."
  }
  validation {
    condition     = alltrue([for v in values(var.agent_nodes) : v.network_prefix == null || (coalesce(v.network_prefix, 24) >= 16 && coalesce(v.network_prefix, 24) <= 30)])
    error_message = "agent_nodes[*].network_prefix must be 16-30."
  }
  validation {
    # 0 would silently mean "untagged" to bpg: omit the field for that instead.
    condition     = alltrue([for v in values(var.agent_nodes) : coalesce(v.vlan_id, 1) >= 1 && coalesce(v.vlan_id, 1) <= 4094])
    error_message = "agent_nodes[*].vlan_id must be 1-4094, or omitted for the untagged mgmt LAN."
  }
  validation {
    # A tagged node on the module-wide gateway / prefix is the Home addressing on another network, and here
    # that is LIVE: talos.tf renders the effective gateway and prefix into the running node's machine config.
    # Spell out both for a node with a tag (as cloudlab's ci-runners module does). The check only reads the
    # fields and renders nothing: with no vlan_id (every node today) it passes and the machine config is unchanged.
    condition     = alltrue([for v in values(var.agent_nodes) : v.vlan_id == null || (v.gateway != null && v.network_prefix != null)])
    error_message = "agent_nodes[*] with a vlan_id must also set gateway and network_prefix (the module-wide values are the untagged mgmt LAN's)."
  }
  default = {
    "agent-node-1" = { node_name = "ai-node1", vm_id = 4301, ip = "192.168.2.47", host_ip = "192.168.2.2", hostname = "agent-node-1", vlan_id = 2, gateway = "192.168.2.1", network_prefix = 24, edge_vip = "192.168.2.51", net_zone = "infra" } # C2 S4
    "agent-node-2" = { node_name = "ai-node2", vm_id = 4302, ip = "192.168.2.48", host_ip = "192.168.2.3", hostname = "agent-node-2", vlan_id = 2, gateway = "192.168.2.1", network_prefix = 24, edge_vip = "192.168.2.51", net_zone = "infra" } # C2 S2
    "agent-node-3" = { node_name = "ai-node3", vm_id = 4303, ip = "192.168.2.49", host_ip = "192.168.2.4", hostname = "agent-node-3", vlan_id = 2, gateway = "192.168.2.1", network_prefix = 24, edge_vip = "192.168.2.51", net_zone = "infra" } # C2 S3
  }
}
