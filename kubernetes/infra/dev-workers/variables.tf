# ---- Proxmox connection (same tofu API token as the Talos infra/ + runners modules) ----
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

# ---- Network (mgmt LAN; matches the Talos + retired ai-lxc + runners modules) ----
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
variable "dns_domain" {
  type    = string
  default = "lan"
}
variable "nameservers" {
  type    = list(string)
  default = ["1.1.1.1", "9.9.9.9"]
}

# ---- Storage ----
variable "vm_datastore" {
  description = "Datastore for the dev-worker VM disks (per-node local NVMe)."
  type        = string
  default     = "local-lvm"
}
variable "image_datastore" {
  description = <<-EOT
    Datastore that holds the downloaded Ubuntu cloud image. qnap-nfs is shared + mounted on all
    nodes (like the runners module), so the image downloads ONCE and every node's VM imports the
    same file. Its 'import' content type must be enabled (Datacenter -> Storage -> qnap-nfs ->
    Content) — VM disk import_from rejects an 'iso'-typed source.
  EOT
  type        = string
  default     = "qnap-nfs"
}
variable "image_download_node" {
  description = "Node that performs the one-time cloud-image download to the shared datastore."
  type        = string
  default     = "ai-node1"
}

# ---- Ubuntu 24.04 LTS (noble) cloud image ----
# NOTE: this is a qcow2 (.img), NOT xz-compressed, so bpg's download_file imports it directly
# (unlike the Talos factory image, which is xz and must be staged by a script — see infra/image.tf).
variable "ubuntu_cloud_image_url" {
  type    = string
  default = "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"
}
variable "ubuntu_cloud_image_file" {
  # DISTINCT filename from the runners module's copy on the SAME shared qnap-nfs datastore, so a
  # `tofu destroy` on either module cannot delete the image out from under the other. Pin a dated
  # copy so a silent upstream re-publish of "current" doesn't change the base out from under a
  # rebuild. MUST end in .qcow2/.raw (not .img): PVE's "import" content type validates by extension.
  type    = string
  default = "noble-server-cloudimg-amd64-20260616-devworker.qcow2"
}

# ---- Dev-worker VM sizing ----
# Interactive Claude Code + Codex + Docker dev boxes. BALLOONED memory (floating < dedicated): idle
# workers sit near floating and only inflate to dedicated under load — important because the Strix
# Halo nodes carve up to ~64 GiB for GPU VRAM and already run a 32 GiB (hard) Talos CP VM, the
# ai-llm LXC (retired 2026-12-08, ADR 0044), and a runner VM. See docs/runbooks/dev-workers.md for the per-node RAM budget.
variable "dev_worker_cores" {
  type    = number
  default = 8
}
variable "dev_worker_memory_mib" {
  description = "Max VM memory (MiB) — the ceiling the balloon can inflate to under load."
  type        = number
  # 16 GiB default ceiling. Genuinely reachable via ballooning: the rarely-used heavyweight LLMs on
  # node2/node3 are behind llama-swap (idle-unload), so once a node's model is unloaded pvestatd can
  # inflate a busy worker up to this ceiling. See docs/runbooks/dev-workers.md.
  # The test-env pool (2026-09-01..10-10, retired by ADR 0037) was meant to take the heavy compose
  # stacks (L/XL/Playwright) off the workers; it never did (#865), so they still run here — one at a
  # time per worker by policy. The busiest worker's 10-day peak was 7.9 GiB (dw4, measured
  # 2026-09-01). dev-worker-6
  # ran a 12 GiB POC via the per-worker memory_mib override until its retirement (2026-09-21); it
  # idled at 3.7 GiB RSS, so the POC never exercised the ceiling — a fleet-wide reduction is decided
  # from the survivors' measured working sets. See docs/runbooks/dev-workers.md.
  default = 16384
}
variable "dev_worker_memory_floating_mib" {
  description = <<-EOT
    Default balloon FLOOR (MiB) — the shared baseline (mirrors the runners module); dw1/dw4
    override it to 12288 via memory_floating_mib in dev_worker_nodes (node1 mitigation, see the
    note there). Low by design (4 GiB): with the heavyweight
    LLMs now idle-unloaded via llama-swap, ballooning works, so the floor only has to cover an
    idle/light worker (~2-3 GiB) with margin and the balloon inflates on demand toward the worker's
    effective ceiling (dev_worker_memory_mib, or a per-worker memory_mib override).
    4 GiB is also what lets a node hold its on-demand heavyweight (~59/71 GiB)
    AND 2 workers-at-floor at once (node3: 71 + cp3 28 + runner 10 + 2*4 = 117 < 125 GiB). During a
    rare heavyweight session the co-located workers are pinned near this floor (light use only).
    See docs/runbooks/dev-workers.md and docs/runbooks/ai-model-swap.md.
  EOT
  type        = number
  default     = 4096
}
variable "dev_worker_rootfs_gb" {
  description = "Root disk (scsi0) size in GiB; cloud-init growpart expands the root fs to fill it at boot, the role's rootfs tag online."
  type        = number
  # 40 -> 60 on 2026-10-09 (plans/2026-10-09-dev-worker-disk-hardening-plan.md W6): every worker's / went
  # under 6% free at least once in the 15 days before (dev-worker-2: 98%). Headroom for what cannot
  # move to /workspace (agent CLIs, $HOME config, hard-coded /tmp writers), not a substitute for that
  # move. local-lvm thin pools on ai-node1/2 were ~57% used (~780 GB free) at the time. Grow only:
  # PVE cannot shrink a disk.
  default = 60
}
variable "dev_worker_workspace_gb" {
  description = "Default blank data disk (scsi1) size in GiB, unless a worker sets workspace_gb in dev_worker_nodes; Ansible mkfs's (ext4 on the whole disk, no partition) and mounts it at /workspace."
  type        = number
  # Shared: raising it grows every worker without a workspace_gb override. Grow ONE worker with its
  # workspace_gb override instead. Grow only: PVE cannot shrink a disk.
  default = 128
}

# ---- SSH public key seeded into the cloud-init `c4` user, so Ansible can reach the guest ----
# Non-secret. Default = the same control-node key the inventory uses (inventory/hosts.yml:
# ansible_ssh_private_key_file ~/.ssh/id_ed25519). Override via TF_VAR_dev_worker_ssh_public_key.
variable "dev_worker_ssh_public_key" {
  type    = string
  default = ""
}

# ---- TWO dev-worker VMs per physical host (was one), plus the operator VM ----
# The base spec is shared: cores + dev_worker_memory_mib (ceiling) + dev_worker_memory_floating_mib
# (floor) are module-wide scalars; this map carries identity (node/vmid/ip/hostname, and role: dev or
# operator) plus OPTIONAL per-VM overrides (memory_floating_mib, memory_mib, workspace_gb, cores and
# cpu_units, documented below).
# Placement (fault isolation): dw1/3 -> node1, dw2/4 -> node2, NO dev-worker on node3 since PR-C2
# (2026-09-23): dev-worker-6 was retired 2026-09-21 and slot 3's original VM (4203) on 2026-09-23,
# to fund a second testpool env node on node3 that was never built (the pool was retired, ADR 0037;
# plans/2026-09-21-retire-dev-workers-3-6-plan.md).
# SLOT != VMID since that re-slot: the surviving VMs kept their vmids and moved DOWN a slot to close
# the numbering gap (4204 -> dev-worker-3, 4205 -> dev-worker-4) by a `tofu state mv` through a
# temporary key — a bare map-key edit would be destroy + create, and Proxmox cannot rename a vmid.
# IPs: consecutive .8-.11 (.12 and .13 freed 2026-09-23 / 2026-09-21; free static block, inside the .2-.50 reserve, below the router DHCP pool at
# .51 — no router change needed). vmids 42xx band (4201, 4202, 4204, 4205; 4203 and 4206 retired) don't collide (Talos 4001-4003, runners
# 4101-4105, AI LXC 5001-5003 (retired), registry 5004). NOTE: cloud-init sets the IP at create and
# lifecycle.ignore_changes=[initialization] means editing `ip` here is DOCUMENTATION ONLY — the live IP
# was changed in-guest (netplan), see docs/runbooks/dev-workers.md. The 2nd worker per node fits because
# the rarely-used heavyweight LLMs on node2/node3 are idle-unloaded (llama-swap) — see ai-model-swap.md.
#
# memory_floating_mib is an OPTIONAL per-worker override of the uniform floor. It exists for exactly
# one reason and should shrink back to nothing once that reason is gone:
#
# The uniform 4 GiB floor above assumes ballooning WORKS — that a busy worker inflates toward the
# 16 GiB ceiling. On ai-node1 it does not. node1 carries 6 VMs plus the ai-llm-1 LXC (96 GiB limit)
# plus the registry LXC on 125 GiB of RAM and sits at ~88% used, which is above PVE's 80% auto-balloon
# threshold, so every balloonable guest there is pinned at its floor permanently. Measured 2026-08-12,
# /proc/vmstat across the fleet:
#
#   worker         node   floor    pswpout        pgmajfault
#   dev-worker-1   node1  12 GiB   ~40M / 13d     230.1M     <- panicked 2026-08-11 22:32
#   dev-worker-4   node1  12 GiB   3.1M / 10d       2.0M
#   dev-worker-2   node2  (float)  70k / 21d      150k
#   dev-worker-3   node3  16 GiB   0               11k       <- NO LONGER TRUE, see 2026-09-11 below (that VM, 4203, retired 2026-09-23)
#
# UPDATE 2026-09-11 — node3 followed node1 and node2; that last row is now the WORST in the fleet.
# dw3 re-measured at pswpout 35.2M / pgmajfault 46.5M (it was 0 / 11k a month ago), ballooned down to
# 4.49 GiB of its 16 GiB ceiling with 145 MiB free inside the guest — sshd could not finish a banner
# exchange. Nothing about dw3 changed; ai-node3's BUDGET did. Since that measurement the node gained
# ~69 GiB of configured memory: ci-runner-6 + ci-runner-7 (24 GiB each, started 2026-08-25),
# dev-worker-6 (12 GiB, 2026-09-01) and reviewer-1 + reviewer-2 (4 GiB each, 2026-09-02). Configured
# total is now 152 GiB on 125 GiB physical (122%), so the node sits at PVE's 80% auto-balloon
# threshold and every balloonable guest there is pinned at its floor — exactly the node1 story above.
# Host PSI stayed 0.00 throughout, because the host was healthy AT dw3's expense: the pain is only
# ever visible inside the guest, never in host pressure. Do not use host PSI to rule this out.
#
# So somebody had already raised node1's two workers to a 12 GiB floor BY HAND, live, to keep them off
# the swap cliff — and because `memory` was not in lifecycle.ignore_changes, the next plain
# `tofu apply` would have silently pulled both back down to 4 GiB on the one node that cannot afford
# it. Codifying the override makes that impossible and makes the mitigation reviewable, which
# ignore_changes would not: ignoring the block would stop tofu managing memory at all and hide the
# next divergence too.
#
# THIS IS A MITIGATION, NOT THE FIX. The fix is node capacity — for node1, cap ai-llm-1's 96 GiB limit.
# "Move a guest to node3" was the advice here until 2026-09-11 and is now WRONG: node3 is the most
# overcommitted host in the fleet (122%), which is what starved dw3. There is no longer a slack node to
# move work to — every one of the three is at or above PVE's 80% auto-balloon threshold, so the real
# fix is reducing total configured memory (the three 24 GiB ci-runners on node3 are the largest single
# block) rather than rebalancing it. When that lands, delete these overrides and let all six share the
# uniform floor again.
variable "dev_worker_nodes" {
  type = map(object({
    node_name = string
    vm_id     = number
    ip        = string
    hostname  = string
    # null => use the uniform dev_worker_memory_floating_mib.
    memory_floating_mib = optional(number)
    # null => use the uniform dev_worker_memory_mib ceiling. Was set on dev-worker-6 only (the
    # 12 GiB downsize POC, 2026-09-01 — 2026-09-21); unused since its retirement, kept as the
    # per-worker override for the fleet-wide reduction discussed on dev_worker_memory_mib above.
    memory_mib = optional(number)
    # null => use the uniform dev_worker_workspace_gb. The /workspace data disk (scsi1) size in GiB
    # for ONE worker. Grow only (PVE cannot shrink a disk). A precondition in main.tf refuses a value
    # below the uniform size; lowering or removing an existing override is NOT caught there, so check
    # the live size (`qm config <vmid>`) before editing one.
    workspace_gb = optional(number)
    # null => use the uniform dev_worker_cores.
    cores = optional(number)
    # null => leave the PVE CPU weight (cpuunits) unset, as it is on every original worker. A value
    # weights this VM against its neighbours under CPU contention only; it reserves nothing.
    cpu_units = optional(number)
    # The VM's second tag: "dev" for a dev worker, "operator" for the operator VM. Only the tag: the
    # Ansible side decides what a VM is from its inventory group (dev_workers or operators).
    role = optional(string, "dev")
  }))
  validation {
    condition     = alltrue([for k, v in var.dev_worker_nodes : contains(["dev", "operator"], v.role)])
    error_message = "dev_worker_nodes[*].role must be \"dev\" or \"operator\"."
  }
  validation {
    # Slot names are load-bearing (the slot gate, OpenBao roles, Gitea logins): a dev entry is
    # dev-worker-N, an operator entry is dev-operator (operator-N is still accepted), and the hostname
    # equals the key. The operator VM was created as operator-1 and renamed dev-operator on 2026-12-28.
    condition = alltrue([for k, v in var.dev_worker_nodes :
      v.hostname == k && can(regex(v.role == "dev" ? "^dev-worker-[0-9]+$" : "^(dev-operator|operator-[0-9]+)$", k))
    ])
    error_message = "Each dev_worker_nodes key must equal its hostname and be dev-worker-N (role dev) or dev-operator / operator-N (role operator)."
  }
  validation {
    # Two entries on one vmid or one address would only fail at apply (vmid) or not at all (address).
    condition = (
      length(distinct([for v in values(var.dev_worker_nodes) : v.vm_id])) == length(var.dev_worker_nodes) &&
      length(distinct([for v in values(var.dev_worker_nodes) : v.ip])) == length(var.dev_worker_nodes)
    )
    error_message = "dev_worker_nodes: every entry needs its own vm_id and its own ip."
  }
  default = {
    # C1 (owner decision 2026-12-29): dev-worker-1..6 move from Home (192.168.0.N, untagged) to the Lab VLAN (VLAN 3,
    # 192.168.3.0/24, gateway 192.168.3.1), same host number (docs/network-plan.md, the Lab table), one at a time.
    # dev-operator is placed on Infra the same way in C2 (infra_vlan_guests, infra-vlan.tf). The entries keep their Home values (ip = "192.168.0.N", no tag): a
    # worker is on Lab only once its name is in lab_vlan_guests (lab-vlan.tf), which derives its Lab address from this
    # ip. So the tree matches the VMs at every moment, and a plan changes no worker's network until its own move adds
    # its name (then `just dev-workers-plan <name>` and `just dev-workers-apply <name>`, docs/runbooks/dev-workers.md).
    # dev-worker-1's floor was raised to 16 GiB by hand outside tofu and codified on 2026-10-09 (operator
    # decision, found by the W6 root-disk plan: plans/2026-10-09-dev-worker-disk-hardening-plan.md).
    "dev-worker-1" = { node_name = "ai-node1", vm_id = 4201, ip = "192.168.0.8", hostname = "dev-worker-1", memory_floating_mib = 16384 }
    # dev-worker-2's floor 4 -> 8 GiB on 2026-11-12 (operator decision, an exception to the dev-worker
    # freeze): the lazy qwen3.8-27b on ai-llm-2 (~23.5 GiB GTT + ~8 GiB RSS) loaded on ai-node2 at ~17:00Z,
    # the node went past PVE's 80% auto-balloon threshold, and pvestatd shrank dw2 to its 4 GiB floor
    # (3.7 GiB visible, 136 MiB free, 25 GB swapped in, 17M major faults): ping answered, SSH timed out in
    # the banner exchange, node_exporter went down. Same signature as dev-worker-4's 2026-09-01 death
    # below. Its working set is ~2.3 GiB used + ~1.6 GiB cache, plus build/test spikes. Hand-applied
    # `qm set 4202 --balloon 8192` + monitor-inflate during the recovery; codified so every apply keeps it.
    # dev-worker-2's /workspace 128 -> 225 GiB on 2026-12-20 (owner-approved dw2 sprint): a Rust lane's warm
    # target dir is ~15 GB, and at 125 GB with 63 GB free (df, just before the grow) dw2 had room for only three lanes with headroom
    # for the rest of its /workspace (worktrees, docker data-root). Hand-applied online, since the
    # workstation does not apply tofu: `qm resize 4202 scsi1 225G` on ai-node2, then `resize2fs /dev/sdb` in
    # the guest (mounted, no reboot). ai-node2's local-lvm thin pool was 62.7% data / 2.4% metadata, 1396 GiB
    # provisioned of 1755 GiB before (1493 after). Codified so the plan stays clean.
    "dev-worker-2" = { node_name = "ai-node2", vm_id = 4202, ip = "192.168.0.9", hostname = "dev-worker-2", memory_floating_mib = 8192, workspace_gb = 225 }
    # Slot 3 = the VM that was dev-worker-4 until 2026-09-23 (vmid 4204, ai-node1), re-slotted by
    # `tofu state mv` (PR-C2, gate G3a-2) with its node1 12 GiB floor; its IP moved .11 -> .10 and its
    # hostname to dev-worker-3 IN-GUEST plus `qm set 4204 --ipconfig0` (initialization is
    # ignore_changes, so the ip/hostname fields here are documentation of that state).
    "dev-worker-3" = { node_name = "ai-node1", vm_id = 4204, ip = "192.168.0.10", hostname = "dev-worker-3", memory_floating_mib = 12288 }
    # Slot 4 = the VM that was dev-worker-5 until 2026-09-23 (vmid 4205, ai-node2), re-slotted the same
    # way (.12 -> .11, hostname dev-worker-4). It KEEPS its 6 GiB floor: the 2026-09-01 swap-death
    # incident — ai-node2 sat ~93% used while talos-env-node-1 (16 GiB fixed, env pool; retired
    # 2026-10-10, ADR 0037) ran there, so ballooning never inflated this worker and a 4 GiB floor thrashed a working session to
    # death (swap full, 20M major faults; same signature as the dw1 2026-08-11 panic). Hand-applied
    # `qm set 4205 --balloon 6144` + monitor-inflate during recovery; codified so every apply keeps
    # it. Shrink back to the uniform floor only after node2's budget has real balloon headroom.
    "dev-worker-4" = { node_name = "ai-node2", vm_id = 4205, ip = "192.168.0.11", hostname = "dev-worker-4", memory_floating_mib = 6144 }
    # dev-operator (created 2026-12-27 as operator-1; renamed 2026-12-28, owner decision, by the moved block
    # in moved.tf, so the VM stays): the VM the operator session moves to from the owner's
    # workstation. Same base image and disks as a dev worker; NOT a dev-worker slot: the slot gate counts
    # only dev-worker-N keys, and Ansible keeps it out of the dev_workers group (the dev_worker role
    # refuses any other hostname), so it gets none of the fleet features (web terminal, platform access,
    # helmtest, dev-worker OpenBao policy). ai-node2 because it has the most balloon-floor room (floors
    # summed 92 of 125 GiB on 2026-12-27; ai-node1 104 and pinned at its floors, ai-node3 116 and hot).
    # With this VM, dev-worker-6 (8 GiB floor; created as dev-worker-8) and ci-runner-10's retirement (10 GiB) all applied,
    # ai-node2's floors sum to 102 of 125 GiB.
    # Floor 12 GiB: on a host at the 80% balloon target the floor is the working memory, and the floors
    # below that are what swapped dw1 (2026-08-11) and dw4 (2026-09-01) to death. 6 vCPU with a CPU
    # weight of 400. On these cgroup-v2 hosts PVE writes cpuunits straight into the guest's cpu.weight, and
    # an unset value is 100 (PVE/CGroup.pm change_cpu_shares; read back 2026-12-27: dev-worker-1, unset,
    # has cpu.weight 100, and dev-worker-3, cpuunits 200, has 200). The 1024 default is cgroup v1's. No VM on
    # ai-node2 sets cpuunits, so 400 is four times their weight. It mostly waits on model APIs, but node2's CI
    # bursts (load 56 on
    # 32 threads, 2026-12-26) must not starve it. Address .13 (owner decision 2026-12-27): it belonged to
    # cloudlab's cloud-ci-9 (vmid 6109), quarantined since 2026-11-17 and retired 2026-12-27. This VM was
    # created at 12:08Z that day, with 6109 stopped and nothing answering ARP for .13, and cloudlab
    # destroyed 6109 at 13:08Z (docs/network-plan.md).
    "dev-operator" = { node_name = "ai-node2", vm_id = 4210, ip = "192.168.0.13", hostname = "dev-operator", role = "operator", cores = 6, cpu_units = 400, memory_floating_mib = 12288 }
    # Slot 3's ORIGINAL VM (vm_id 4203, .10, ai-node3) RETIRED 2026-09-23 (PR-C2, gate G3a-2) once the
    # operator declared its work done: the last dev-worker on node3, 16.3 GiB measured, retired to fund
    # a second testpool env node there (never built, ADR 0037). Its 2026-09-11 starvation story (pinned at the 4 GiB floor
    # with 145 MiB free and 46.5M major faults when ~69 GiB of new guests landed on node3; the fix was
    # a hand-applied 12 GiB floor) went with it — the new slot 3 sits on node1 with node1's floor.
    # The FIRST dev-worker-6 (vm_id 4206, .13, ai-node3) RETIRED 2026-09-21 (PR-C1, gate G3a-1) for the same
    # reason: the parent plan's margin test needs ai-node3 to keep 43 GiB available with the qwen3.8
    # model idle and the node had 25.2 GiB; dw6 held a MEASURED 3.7 GiB RSS (idle: 7-day CPU 1.7 %,
    # load 0.01). Operator decision 2026-09-21: retire both, keep four workers, close the numbering
    # gaps (dw4 -> dev-worker-3/.10 and dw5 -> dev-worker-4/.11 by state migration; vmids stay).
    # The 12 GiB-ceiling POC that lived here (memory_mib = 12288, hand-applied 2026-09-01) ends
    # with the VM: its finding is that the ceiling was never the constraint — dw6 idled at
    # 3.7 GiB RSS — so the fleet-wide reduction it was meant to justify is decided from the
    # survivors' measured working sets, not from this POC.
    # dev-worker-5 and dev-worker-6 (2026-12-27, owner decision: two more development workers), on vmids
    # 4207/4208. Created as dev-worker-7/8 while slots 5 and 6 were still retired; renamed to slots 5 and 6 on
    # 2026-12-28 (owner decision) by the moved blocks in moved.tf, so the VMs stay. Slots 7 and 8 moved to
    # RETIRED_SLOTS in devworker-provision-job.yaml; the identities of the first slots 5 and 6 (retired
    # 2026-09-21/23) had been purged there daily since, so the reused names start clean. Addresses .45/.46:
    # ADR 0044's rollback window ended on the owner's word on 2026-12-27 (docs/network-plan.md).
    # dev-worker-6's floor is 8 GiB (dw2's), not the uniform 4: the fleet's 7-day working sets averaged 3-4 GiB
    # and peaked at 9-12 GiB (2026-12-27), and 4/6 GiB floors are what swapped dw1 and dw4 to death.
    # dev-worker-5 keeps the uniform 4 GiB floor (no override; owner decision 2026-12-27): ai-node1 processes
    # data with a dead fan, and its floors would reach 112 of 125 GiB at 8 GiB; at 4 GiB they reach 108. A
    # floor raise for it needs room on ai-node1 first.
    # dev-worker-5 on ai-node1: its thin pool had the most room (56% used vs node2's 74%; the alert is at
    # 85%), and dev workers fill /workspace (76-163 GB in use on dw1-dw4). dev-worker-6 on ai-node2 once
    # ci-runner-10 (floor 10 GiB, a 320 GB disk) is retired there (owner decision 2026-12-27): apply it
    # only after that destroy. ai-node3 gets neither (the hottest host, floors 116 of 125 GiB).
    "dev-worker-5" = { node_name = "ai-node1", vm_id = 4207, ip = "192.168.0.45", hostname = "dev-worker-5" }
    "dev-worker-6" = { node_name = "ai-node2", vm_id = 4208, ip = "192.168.0.46", hostname = "dev-worker-6", memory_floating_mib = 8192 }
  }
}
