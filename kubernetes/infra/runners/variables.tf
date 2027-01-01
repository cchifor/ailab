# ---- Proxmox connection (same tofu API token as the Talos infra/ + storage modules) ----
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

# ---- Network (mgmt LAN; matches the Talos + retired ai-lxc modules) ----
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
  description = "Datastore for the runner VM disks (per-node local NVMe)."
  type        = string
  default     = "local-lvm"
}
variable "image_datastore" {
  description = <<-EOT
    Datastore that holds the downloaded Ubuntu cloud image. qnap-nfs is shared + mounted on all
    nodes (like the retired ai-lxc template), so the image downloads ONCE and every node's VM imports the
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
  # Pin a dated copy so a silent upstream re-publish of "current" doesn't change the base out from
  # under a rebuild. Refresh deliberately (bump the date) when you want a newer image.
  # MUST end in .qcow2/.raw (not .img): the Ubuntu cloud image is qcow2 data, and PVE's "import"
  # content type validates by extension and rejects .img.
  type    = string
  default = "noble-server-cloudimg-amd64-20260616.qcow2"
}

# ---- Runner VM sizing ----
# Bigger than the cramped Hyper-V pool (4 vCPU / 1-8 GiB dyn): the platform CI runs heavy
# docker-compose e2e stacks + Buildx + k6. The runner *service* cgroup is capped at MemoryMax=10G
# (ansible role, to satisfy platform's runner-health canary); compose containers run under dockerd
# (outside that cgroup), so 24 GiB leaves ~14 GiB for them + the OS. 120 GiB disk + the role's
# reclaim/daemon.json GC fix the disk-fill problem the Hyper-V VMs hit. Hosts have ample headroom
# (~66 cores / ~119 GiB free each after Talos + AI LXC).
variable "runner_cores" {
  type    = number
  default = 8
}
variable "runner_memory_mib" {
  description = "Max VM memory (MiB) — the ceiling the balloon can inflate to under CI load."
  type        = number
  default     = 24576
}
variable "runner_memory_floating_mib" {
  description = <<-EOT
    Min VM memory (MiB) = the virtio-balloon floor. floating < dedicated enables ballooning: idle
    runners release RAM back toward this value, and the balloon deflates on demand up to
    runner_memory_mib under load. Independent of the runner service's systemd MemoryMax=10G (a cgroup
    cap, set in the ansible role) — the canary checks that, not the balloon. Set equal to
    runner_memory_mib to disable ballooning.

    Was 12 GiB (fixing cchifor/platform#620: at ~80% host RAM, pvestatd ballooned idle runners to
    1-2 GiB and CI jobs OOM-killed at exit 137). Now 10 GiB — the runner-service systemd cgroup cap
    (MemoryMax=10G): the observed CI-job working set peaks ~7 GiB (idle ~1-2 GiB, busy ~10% of the
    time), so 10 GiB still covers the peak while the balloon inflates to 24 GiB under load, and it
    frees ~2 GiB/runner (~10 GiB cluster-wide) now that the host RAM is no longer dominated by the
    pinned heavyweight LLMs (llama-swap idle-unload — docs/runbooks/ai-model-swap.md). DO NOT go below
    10 GiB: that would let pvestatd squeeze the guest under the runner's own cgroup cap and re-open
    #620. Validate under a two-heavy-jobs-on-one-host CI run before relying on the freed RAM.
  EOT
  type        = number
  default     = 10240 # 10 GiB balloon floor = runner-service MemoryMax cap; was 12288 — see cchifor/platform#620
}
variable "runner_reboot_after_update" {
  description = "Let bpg reboot a runner whose apply left non-hotpluggable config pending. false (default): changes stay pending until the runner is drained and stopped/started by hand (ADR 0042, docs/runbooks/ci-runners.md)."
  type        = bool
  default     = false
}

variable "runner_disk_cache" {
  description = "Proxmox/QEMU cache mode for the runner root disks. \"unsafe\" drops guest flushes (ADR 0042); \"none\" is the old O_DIRECT behaviour with flushes passed through."
  type        = string
  default     = "unsafe"
  validation {
    condition     = contains(["none", "writethrough", "writeback", "directsync", "unsafe"], var.runner_disk_cache)
    error_message = "runner_disk_cache must be one of none, writethrough, writeback, directsync, unsafe."
  }
}

variable "runner_rootfs_gb" {
  description = <<-EOT
    Runner root disk (GB). 250 since 2026-11-17; 200 from 2026-08-12; 120 before.

    250 (owner-approved 2026-11-17, NVMe wear): CI churn writes ~1 TB/day per runner, and ~1 TB/day of
    the fleet's writes came from FULL wipes (build cache wiped 170x in 8 days, ~25 GB each; full image
    prunes 118x) that the next jobs re-pull and rebuild. With the build-cache cap at 40 GB (#1832) and
    the workbricks cache at 45 GiB (workbricks #445), 200 GB left only 4-15% free at the 7-day image
    peak (~40 GB of images), so 7 of 8 runners would still cross the 88% full-prune line.
    Applied 2026-11-17 the same way as the 08-12 growth below, so no runner rebooted: per runner
    `qm resize <vmid> scsi0 250G` LIVE, then `just runners --tags rootfs --limit <runner>`
    (roles/rootfs_grow: growpart + resize2fs online), then this value; `tofu plan` was a no-op.
    Result: / at 242G on all eight, 56-74% used right after.

    200 (2026-08-12, was 120): 120 was not enough, and the shortfall was reddening CI jobs.

    Measured 2026-08-12 over the ~2.2d Prometheus retains: root-fs peaks of 91/93/92/97/91% across
    ci-runner-1..5. gitea-runner-cleanup.sh treats >=92% as CRITICAL and will then prune THROUGH a
    live job — the containerd-GC race that reds ~10 CI jobs/day and that ailab#249 + #314 exist to
    avoid. THREE of five runners crossed that line, so the disk size was quietly re-opening a bug two
    changes had already fixed. ci-runner-4 reached 97%; ENOSPC at actions/checkout starts near 100%.

    The steady contents are ~95-105 GB and most of it is irreducible working set, not garbage:
    images 20-39, build cache 14-20 (capped), ~/.cache 8-10 (buildx+uv, unmanaged), node-compile-cache
    4-5 (bounded by systemd-tmpfiles 30d), work/ 3-4, actions-runner/_work 1.8, swapfile 8, plus OS.
    Pruning harder is the wrong lever: the cheap windowed prunes already run every 15 min, and the
    unwindowed ones cost a full re-pull on the next job.

    200 GB takes the sawtooth peak from ~97% to ~58%, which puts CRITICAL_PCT (92) out of reach in
    normal operation. It is close to free: local-lvm is LVM-thin and allocate-on-write, measured at
    39.26% used on ai-node1 and 19.93% on ai-node3 with >1 TB free on each, so a larger declared size
    consumes nothing until written. It does not give space back by itself, though: blocks the guest
    frees stay allocated in the thin pool until they are trimmed. The cloud image's online `discard`
    did not do that (2026-11-18: the cleanup freed ~50 GB in ci-runner-1 and its thin LV shrank by
    1.2 GB; scattered small discards cannot free whole 64 KiB chunks, and ext4 then skips those groups
    on fstrim). Since #1858 the gitea_runner role mounts / nodiscard and trims it nightly in chunks
    (docs/runbooks/ci-runners.md, "Thin-pool trim"), so a runner's thin LV follows what the guest
    holds rather than its high-water mark.

    RESIZE SEMANTICS, checked against the bpg provider docs rather than assumed. Increasing this is an
    IN-PLACE resize — it does NOT replace the VM. But it is not free either: the provider applies a
    live resize only when `disk` is in the VM's `hotplug` list, and this module sets no `hotplug` at
    all, so a `tofu apply` that changes this value WILL REBOOT THE RUNNERS. That is survivable but not
    something to trigger unaware mid-CI. (An earlier revision of this comment also claimed a DECREASE
    forces replacement; the docs do not say that, so the claim is withdrawn rather than restated —
    shrinking is untested here and should be treated as unsupported.)

    The guest also needs `growpart /dev/sda 1 && resize2fs /dev/sda1` — cloud-init only grows the root
    fs on FIRST boot. The live runners were grown exactly that way on 2026-08-12 (qm disk resize, then
    growpart + resize2fs online, ext4 grows mounted). The 2026-11-17 growth to 250G was applied the
    same way, so declared and actual agree at 250 GB, the live size, and a plan is a no-op: no reboot
    is pending from either change. A rebuilt runner picks the size up from cloud-init instead and needs
    neither step.
  EOT
  type        = number
  default     = 250
}

# ---- SSH public key seeded into the cloud-init `ubuntu` user, so Ansible can reach the guest ----
# Non-secret. Default = the same control-node key the inventory uses (inventory/hosts.yml:
# ansible_ssh_private_key_file ~/.ssh/id_ed25519). Override via TF_VAR_runner_ssh_public_key.
variable "runner_ssh_public_key" {
  type    = string
  default = ""
}

# ---- Runner VMs — 5 active: node1 ×2, node2 ×2, node3 ×1 (node3's 2nd is deferred) ----
# See docs/decisions/0013-ci-self-hosted-runners.md (Update 2026-07-01) + the plan
# plans/2026-07-01-scale-ci-runners-to-6-plan.md. Every runner draws identical sizing from the shared
# runner_* vars above; only node_name/vm_id/ip/hostname differ (that identity is what proves "same
# config"). The LIVE runner IPs are .14-.18 (renumbered in-guest — see the runner_nodes default below +
# docs/runbooks/ci-runners.md). The ORIGINAL allocation .47/.48/.49 (1-3) + .33/.34 (4-5) was later
# VACATED by that renumber and reused by the ADR 0019 agent-nodes (kubernetes/infra/agent-nodes). All sit
# inside the static-reserved block (.2-.50, outside the router DHCP pool that bit the AI LXCs at .51-.53).
# vmids 4101-4105 don't collide (Talos 4001-4003, dev-workers 42xx, AI LXC 5001-5003, registry 5004).
#
# ci-runner-6 (node3, .19 / vmid 4106) was DEFERRED here per ADR 0013 (2026-07-01: node3 had no room
# for a second runner while its qwen3.5-122b LLM was loaded). The deferral was lifted 2026-08-25 and
# ci-runner-6..10 were built -- but OUT-OF-BAND, by hand, not through this module.
#
# The 2026-08-25 placement measurement that chose the nodes is kept below because it is still the
# rationale for where they run, and the node placement it produced is CORRECT and matches the live
# estate. Placement follows a floor-budget measurement, not free RAM: what bounds a node is the sum of
# guest balloon FLOORS (which ballooning can never reclaim below) plus its LLM when loaded, against
# 124.9 GiB physical less ~5 GiB host.
#   node1: floors 84.0 + qwen3.6-35b 24 = 108 -> 12 GiB spare
#   node2: floors 68.0 + qwen3.6-35b 24 =  92 -> 28 GiB spare
#   node3: floors 82.0 + qwen3.5-122b 71 = 153 -> OVERSUBSCRIBED
#
# HISTORICAL — reason 1 below is NO LONGER TRUE, kept because reason 2 still is.
#
# RESOLVED 2026-09-07: ci-runner-6..10 WERE imported and are now fully under management.
# terraform.tfstate (serial 43) holds proxmox_virtual_environment_vm.runner for every live runner,
# so `tofu plan` sees them and an apply no longer tries to create existing vmids. The entries below
# are UNCOMMENTED and reconciled. Leaving the old "NOT IN STATE / DO NOT UNCOMMENT" banner in place
# was actively misleading: it told a reader the opposite of the state on disk, which is how a
# well-intentioned `qm destroy` would have silently drifted state out from under this module.
#
# Reason 2 stands and is why the IP column is still load-bearing:
#
#   THREE OF THE IPs WERE WRONG AND POINTED AT ANOTHER CLUSTER. The entries as written declared
#      ci-runner-7/8/9 at .20/.21/.22. Those addresses belong to the cloudlab GPU hosts cloud1/2/3
#      (bare metal, separate Proxmox cluster, separate repo) -- they are NOT ailab addresses. The
#      runners were moved off them on 2026-09-03. Live mapping, verified by node_exporter nodename:
#          ci-runner-6  .19  ai-node3  vmid 4106
#          ci-runner-7  .29  ai-node3  vmid 4107   (was wrongly declared .20 = cloud1)
#          ci-runner-8  .30  ai-node1  vmid 4108   (was wrongly declared .21 = cloud2)
#          ci-runner-9  .31  ai-node2  vmid 4109   (was wrongly declared .22 = cloud3)
#          ci-runner-10 .23  ai-node2  vmid 4110   (retired 2026-12-27)
#
# `lifecycle { ignore_changes = [initialization] }` means `ip` here is DOCUMENTATION ONLY for an
# existing VM -- but it is NOT documentation-only at CREATE time, which is exactly the path an
# un-imported apply would take. That is how the 2026-09-03 collisions happened.
#
# To bring them under management: import each one, then uncomment its entry and reconcile sizing
# against the live VM.
#   tofu import 'proxmox_virtual_environment_vm.runner["ci-runner-6"]' ai-node3/4106
# docs/network-plan.md is the IPAM registry and the only place these addresses are written down.
variable "runner_nodes" {
  type = map(object({
    node_name = string
    vm_id     = number
    ip        = string
    hostname  = string
    # Optional per-runner memory CEILING (MiB); null = runner_memory_mib. Set it equal to
    # memory_floating_mib to pin a runner at a fixed size (no ballooning), e.g. on a host whose free
    # memory is a reserve for something else (ci-runner-9 on ai-node3: the qwen3.8-27b lazy load).
    # Setting it BELOW the global runner_memory_floating_mib also needs memory_floating_mib, or the
    # main.tf precondition (floor <= ceiling, both effective per-runner values) fails the plan.
    memory_mib = optional(number)
    # Optional per-runner balloon floor (MiB); null = runner_memory_floating_mib.
    memory_floating_mib = optional(number)
    # Optional per-runner root-disk size (GB); null = runner_rootfs_gb. GROW ONLY: the provider cannot
    # shrink a disk. Grown live first (qm resize + growpart + resize2fs, no reboot), then recorded here,
    # so `tofu plan` reads it back as a no-op - the same live-then-record pattern as the D1 write caps.
    rootfs_gb = optional(number)
    # Optional per-runner root-disk WRITE cap; null = uncapped. Rendered as bpg disk.speed (main.tf)
    # with the burstable value equal to the cap, i.e. Proxmox mbps_wr = mbps_wr_max and
    # iops_wr = iops_wr_max. Units: MiB/s (bpg says "megabytes", but 30 gives QEMU
    # bps-write 31457280 = 30 x 1048576) and write IOPS. See the D1 note above ci-runner-1.
    disk_write_mibps = optional(number)
    disk_write_iops  = optional(number)
  }))
  validation {
    # A limit of 0 means "no limit" to QEMU (bpg reads an unset limit back as 0), so 0 is not how to
    # remove a cap: delete the field instead.
    condition     = alltrue([for v in values(var.runner_nodes) : coalesce(v.disk_write_mibps, 1) > 0 && coalesce(v.disk_write_iops, 1) > 0])
    error_message = "runner_nodes[*].disk_write_mibps and disk_write_iops must be > 0, or omitted for no cap."
  }
  default = {
    # ci-runner-1..5: consecutive IPs .14-.18, managed here. The commented 6..10 are out-of-band;
    # their real addresses are in the header note above and in docs/network-plan.md. cloud-init sets the IP at create
    # and lifecycle.ignore_changes=[initialization] makes editing `ip` here DOCUMENTATION ONLY — the live
    # IPs were changed in-guest via netplan (see docs/runbooks/ci-runners.md).
    #
    # 2026-11-19 later (owner): ai-node1's runners (ci-runner-1/-4/-9) UNCAPPED. node1's CPU fans now run an
    # aggressive EC curve (ec_su_axb35 driver, Secure Boot off on node1) and its NVMe dropped from 78 C to
    # ~50 C; this morning's 4-8 s cp1 stalls came with the drive above its 86 C warning temperature. The host's
    # writeback bound (2 GiB dirty_bytes, pve_base) still limits how fast they can dirty page cache.
    # This depends on the fan curve. The driver and the curve are managed by the pve_ec_fan role (#1869), applied
    # on all three hosts, so a reboot keeps them. Since #1945 (2026-11-22) the curve is the quiet one plus
    # ec-fan-governor (fans steady at 40 % under CI); node1's NVMe composite stayed at or below 60 C through
    # its first night. Re-cap trigger: if node1 runs without the curve (driver not loaded, ec-fan-profile or
    # ec-fan-governor down; the role's ProxmoxEcFan* / ProxmoxCpuFan* alerts), or its NVMe composite passes 70 C
    # under load, put ci-runner-1/-4/-9 back to 60 MiB/s until the curve is back. The stall budget below applies too.
    # 2026-11-19 (owner): ALL on-prem runners at 60 MiB/s (node1's are superseded by the entry above), no IOPS cap, with cache=unsafe
    # (var.runner_disk_cache, ADR 0042). At 30 MiB/s, Postgres-heavy suites died on these runners
    # (workbricks verify: 14/32 failed on node2 and 3/14 on node1 over 48 h, against 0/37 at 60 MiB/s on node3).
    # Most of the I/O those suites need is fsync, which cache=unsafe takes off the drive. The cap stays
    # as the host-memory guard: it bounds how fast a runner can dirty host page cache.
    # The D1d rollback rule below ("a cp2 minute > 1 s -> node2 back to 30") is RETIRED: with cache=unsafe the
    # runners' fsyncs no longer reach the drive, so a single slow etcd minute no longer points at CI. It is
    # REPLACED by a stall budget: if a node's etcd member has more than 30 minutes a day with 1-min WAL fsync
    # p99 > 0.5 s on two consecutive days (11-18/19 baseline: 18 / 14 / 8 per day), that node's runners go back
    # to 30 MiB/s and the owner is told. Wear: alert AiNodeNvmeWearHigh (ci-runners-rules.yaml) is info only
    # since 2026-11-28; the drives run to failure, so runners are NOT paused for wear (owner, 2026-11-27).
    # Both rules are in ADR 0042. History below.
    # DISK WRITE CAPS (D1, owner-delegated 2026-11-17): 30 MiB/s, burstable 30, 1000 write IOPS,
    # burstable 1000, on the six ai-node1/ai-node2 runners: ci-runner-1, -4, -9 (ai-node1) and
    # ci-runner-2, -5, -10 (ai-node2). ci-runner-3 and ci-runner-6 (ai-node3) are NOT capped.
    # Why: Kubernetes control-plane write stalls came from CI write bursts on the hosts' worn NVMe
    # drives. cp1/cp2 etcd fsync p99 reached 1-6 s during 128-162 MB/s CI write bursts. At the 25-min
    # checkpoint after the caps went on, cp1's stall-minutes went from 18 in the preceding 3 h to 0.
    # How it was applied: LIVE, per VM, with no restart:
    #   qm set <vmid> --scsi0 <existing>,mbps_wr=30,mbps_wr_max=30,iops_wr=1000,iops_wr_max=1000
    # QEMU confirms bps-write 31457280, bps-write-max 31457280, iops-write 1000. These fields only
    # record that state: `tofu plan` with them is a no-op, and without them it plans the caps away.
    # To remove a cap: delete the runner's disk_write_* fields. The plan shows an in-place
    # `- speed { ... } -> null` on that runner, and the apply clears it live (QEMU's
    # block_set_io_throttle; no restart, as when relay-worker-1's throttle was removed in #1706).
    # Do NOT set 0 to remove one: the validation above rejects it.
    # ROOT DISKS 250 -> 320 GB on the five ai-node1/ai-node2 runners (ci-runner-1, -2, -4, -5, -10), grown
    # LIVE 2026-11-26 (owner-approved; qm resize + growpart + resize2fs, jobs kept running): they sat at
    # 75-82% (CIRunnerDiskPressureSustained on all of them) because workbricks' per-event Rust caches
    # (~80 GiB working set) outgrew the #1832 budget; now 57-62%, the cleanup's designed resting state,
    # so the pressure path stops pruning hot caches (each prune re-pull/rebuild is NVMe writes). The
    # ai-node3 runners are NOT grown: node3's thin pool is 94% provisioned. The workbricks push-runner
    # label change is the other half (one event cache per runner).
    #
    # C1 (owner decision 2026-12-29): every runner in this map moves from Home (192.168.0.N, untagged) to the Lab VLAN
    # (VLAN 3, 192.168.3.0/24, gateway 192.168.3.1), same host number (docs/network-plan.md, the Lab table), one at a
    # time. The entries keep their Home values (ip = "192.168.0.N", no tag): a runner is on Lab only once its name is in
    # lab_vlan_guests (lab-vlan.tf), which derives its Lab address from this ip. So the tree matches the VMs at every
    # moment, and a plan changes no runner's network until its own move adds its name.
    "ci-runner-1" = { node_name = "ai-node1", vm_id = 4101, ip = "192.168.0.14", hostname = "ci-runner-1", rootfs_gb = 320, memory_floating_mib = 14336 } # floor: see ci-runner-4
    # Cost of 30 MiB/s (why D1c, #1838, raised node2 to 45 at ~19:45Z on 2026-11-17): a workbricks stack Postgres on
    # ci-runner-5 crashed into recovery (io pressure full avg10 85%, no OOM), cold workbricks jobs spend 8-14 min
    # writing, and I/O-heavy suites time out (relay release/holder tests, 21 suite timeouts on ci-runner-10).
    # Rolled back to 30 at 20:29Z (#1840) by the D1d rule "any cp2 minute with etcd WAL fsync p99 > 1 s -> node2 back
    # to 30": cp2 hit 4.46 s at 20:27Z (node2 NVMe 79% busy). Raise again only after a clean night, one node at a
    # time, in daytime, comparing cp2 stall-minutes against node2 job failures.
    "ci-runner-2" = { node_name = "ai-node2", vm_id = 4102, ip = "192.168.0.15", hostname = "ci-runner-2", rootfs_gb = 320, disk_write_mibps = 60 } # write cap: D1, above ci-runner-1
    # D1d rule (2026-11-17 23:08Z): node3 runners capped at 60 MiB/s (no IOPS cap) after cp3 -- the etcd LEADER --
    # hit a 1-min WAL fsync p99 of 0.51 s while these two uncapped runners burst to 109-220 MiB/s; that night the
    # node1 runners were paused in Gitea (cp1 degraded), so CI load shifted here. node3 has the healthiest NVMe
    # (55% life used), so 60 is twice the node1/node2 cap. Lift only after a clean daytime check of cp3.
    "ci-runner-3" = { node_name = "ai-node3", vm_id = 4103, ip = "192.168.0.16", hostname = "ci-runner-3", disk_write_mibps = 60 }
    # ci-runner-4 and ci-runner-9 (both ai-node1): floor 14 GiB, raised live 2026-11-16 (owner-approved).
    # ai-node1 sits at pvestatd's ~80% auto-balloon line ALL DAY, so its runners never inflate above
    # their floor: the floor is their working size (Prometheus 2026-11-15 17Z to 2026-11-16 07Z: 7.4-9.8
    # GiB, flat), while node2's float to 12-13.5 and node3's to 24. At 10 GiB a heavy job (workbricks'
    # full profile, ~20 containers) loses its file cache and swap-thrashes: ci-runner-9 hit 43% full
    # IO pressure and ~85% of node1's single NVMe (80% util), slowing ci-runner-4 and talos-cp1 too;
    # every workbricks stack-lane failure 2026-11-15 23:16Z onward ran on r4 or r9. 14 GiB matches what
    # the node2 runners passed the same jobs with.
    # ci-runner-1 (also node1): raised to 14 GiB live 2026-11-17 (owner-approved), for parity with r4/r9.
    # Fleet-wide, workbricks' tenants stack lane failed ~30% of runs on runners under 11.4 GiB vs <1% above
    # (dev-worker-2, 179 runs since 11-14); r1's own sample was small (1 failure in 5 runs). All three
    # node1 runners now sit at 14 GiB. Check node1's free memory (`free -g` on the host) before raising more.
    "ci-runner-4" = { node_name = "ai-node1", vm_id = 4104, ip = "192.168.0.17", hostname = "ci-runner-4", rootfs_gb = 320, memory_floating_mib = 14336 } # uncapped 2026-11-19, see the note above ci-runner-1
    "ci-runner-5" = { node_name = "ai-node2", vm_id = 4105, ip = "192.168.0.18", hostname = "ci-runner-5", rootfs_gb = 320, disk_write_mibps = 60 }       # write cap: D1, above ci-runner-1
    "ci-runner-6" = { node_name = "ai-node3", vm_id = 4106, ip = "192.168.0.19", hostname = "ci-runner-6", disk_write_mibps = 60 }
    # ci-runner-7 (vm_id 4107, .29, ai-node3) RETIRED 2026-09-16 — removed from this map so the next
    # apply destroys it. Retired to free ai-node3 for a qwen3.8-27b-ailab instance: the VM held a
    # MEASURED 10.40 GiB RSS, which takes node3's 7-day-minimum MemAvailable from 18.15 GiB to ~28.6
    # and makes a 22.46 GiB lazy model load safe there (+6.1 GiB margin). Before this, NO node in the
    # estate could absorb that load at its weekly floor — node1 sits at 4.73 GiB and node3 at 18.15,
    # and a lazy load arrives all at once. The Gitea registration (runner id 14) was drained via the
    # API's `disabled` flag, then deleted; the stale ci-runner-8 registration (id 18, offline since
    # its 2026-09-12 retirement) was deleted in the same pass, because check-ci-runners.py:181-182
    # fails CLOSED on ANY duplicate runner name and orphans were accumulating.
    # NO RENUMBERING: ci-runner-9/-10 keep their names. A runner's Gitea name is fixed at
    # registration (EditActionRunnerOption carries only `disabled`; the daemon's Declare RPC
    # re-declares labels and version, never the name), so "renaming" means delete .runner and
    # re-register, which mints a NEW runner id and orphans the old row. It would also break the
    # `vmid == 4100+N` invariant that still holds across every remaining runner, and the map key here
    # IS the for_each key — changing it is a destroy+create of a 200 GB VM, not a rename.
    # ci-runner-8 (vm_id 4108, .30, ai-node1) RETIRED 2026-09-12 — removed from this map so the next
    # apply destroys it. It is the straight REVERT of the trade commit 1acd59cc made: that commit
    # retired node1's qwen3.8-27b instance and spent the freed memory on two new runners, in its own
    # words "turns a reservation that can never be met into two CI runners at the 10 GiB balloon
    # floor". The reservation is being met again — see the retired ai-lxc/models.yaml (git history before 2026-12-08) — so the
    # trade is being unwound, and this is the runner it created on node1.
    #
    # WHY THIS ONE AND NOT ci-runner-9, which is also on node1: ci-runner-9 is here by a LATER and
    # UNRELATED decision. It was migrated ai-node2 -> ai-node1 on 2026-09-07 specifically to pull
    # ~10 GiB off node2, which was floor-pinning its dev-workers and whose MemAvailable still bottoms
    # out at 2.43 GiB over 13 days (measured). Removing ci-runner-9 from node1 would push it back and
    # re-create the crisis that move solved. ci-runner-8 carries no such history.
    #
    # .30 returns to the free pool; docs/network-plan.md is the IPAM registry and records it.
    # ci-runner-9 MOVED ai-node2 -> ai-node1 on 2026-09-07 (offline qm migrate) to pull ~10 GiB off
    # ai-node2, which was floor-pinning its dev-workers. Placement here reflects the live estate.
    # ci-runner-9 MOVED ai-node1 -> ai-node3 on 2026-11-26 (owner: "balance the runners over the 3 nodes";
    # drained, fstrim'd, offline qm migrate --with-local-disks). Runners went 3/3/2 -> 2/3/3. Measured
    # before the move (7d): ai-node1 MemAvailable floor 9.6 GB / NVMe 95% used (+10 pts in 14 d) / 2.6 TB
    # written per day / CPU 37%; ai-node2 15.7 GB / 92% / 2.7 TB / 29%; ai-node3 41.2 GB / 60% / 1.8 TB /
    # 16%. Every runner writes 390-680 GB/day and runs 1300-2000 tasks/week on the same label, so the
    # load is interchangeable and node3 is the only host with endurance, memory and CPU to spare.
    # Not back to ai-node2 (the 2026-09-07 reason above still holds). On ai-node3 it is PINNED at
    # 14 GiB (memory_mib = floor, no ballooning) so it costs node3 a fixed 14 GiB: node3's free memory
    # is the reserve for qwen3.8-27b's ~22.45 GiB LAZY load (the retired ai-lxc/models.yaml; ci-runner-7 was
    # retired for it), and node3's own floaters ci-runner-3/-6 stay the balloon slack. 14 GiB is what
    # it already ran at on ai-node1, so no regression for its jobs. Write cap 60 MiB/s = the node3
    # rule (D1d, above ci-runner-3): cp3 is the etcd leader. State: `tofu state rm` + `tofu import
    # 'proxmox_virtual_environment_vm.runner["ci-runner-9"]' ai-node3/4109` (no `migrate = true` here,
    # so a bare node_name change would plan a destroy+create).
    "ci-runner-9" = { node_name = "ai-node3", vm_id = 4109, ip = "192.168.0.31", hostname = "ci-runner-9", memory_mib = 14336, memory_floating_mib = 14336, disk_write_mibps = 60 } # pinned 14 GiB + node3 write cap, see above
    # ci-runner-10 (vm_id 4110, .23, ai-node2) RETIRED 2026-12-27 (owner decision): removed from this map
    # so the next apply destroys it and its 320 GB disk. It frees ai-node2's balloon floor (10 GiB) and
    # thin pool for dev-worker-8, now dev-worker-6 (kubernetes/infra/dev-workers). ORDER (owner decision 2026-12-27): the drain
    # (runner disabled in Gitea, its running job ended) and a plan showing exactly 2 to destroy come BEFORE
    # the merge, because after the merge ANY apply of this module destroys VM 4110; the targeted destroy
    # follows the merge at once. stop_on_destroy = true hard-stops the VM, so a job still running at that
    # moment is cut. Its Gitea registration is deleted after the destroy (check-ci-runners.py fails closed on
    # duplicate runner names). .23 is free once VM 4110 is gone (docs/network-plan.md).
  }
}
