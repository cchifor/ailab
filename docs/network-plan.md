# Network plan (authoritative)

This file is the human-readable source of truth; the machine-readable copy lives in
`inventory/hosts.yml` (consumed by Ansible) and `tofu/terraform.tfvars` (consumed by OpenTofu).
Keep them in sync.

## Existing networks

| Network | Purpose | Notes |
|---|---|---|
| `192.168.0.0/23` | UniFi network `Home` (gateway `.0.1`, a UniFi UXG) | ONE /23, verified on the UniFi controller 2026-10-27. The lower half is the Proxmox management LAN (nodes `.2/.3/.4`, UI `https://192.168.0.2:8006`) and this file's static registry; the upper half holds the QNAP (`ai-storage` = `192.168.1.225`), the UniFi Cloud Key (`192.168.1.152`) and DHCP clients. Same L2 segment, not routed |
| `192.168.2.0/24`, `.20`, `.25`, `.30`, `.40`, `.50`, `.60`, `.99` | UniFi VLANs Infra (VLAN 2; the edge VIP is `192.168.2.51` there, reserved for it: no guest and no DHCP range may take it; C2 moves the cluster's control planes into it, `docs/runbooks/infra-zone-move.md`; it was named Lab until the owner's 2026-12-29 naming, which C1 applies on the controller first), Smarthome, Automation, Appliances, Cameras, Trusted, Guest, Mgmt | Routed through the UXG. Trusted (`.50`) and Mgmt (`.99`) are trusted sources for the edge's private hosts (`docs/standards/edge-ingress.md`) |
| `192.168.3.0/24` | UniFi network `Lab` (VLAN 3, gateway and DNS `192.168.3.1`, the UXG; a zone of its own): the untrusted guests, which run agent- and PR-written code | New for C1 (owner decision 2026-12-29). Every guest on it is static, with the host number it had on `Home` (`192.168.0.N` → `192.168.3.N`); DHCP only `.240`–`.250`. ailab allocates its statics in the table "Lab (VLAN 3)" below. In the edge's LAN tier, never its admin tier (`kubernetes/edge/hostnames.yaml`) |

The eight VLANs of the second row (`192.168.2.0/24`, `.20`, `.25`, `.30`, `.40`, `.50`, `.60` and `.99`, each a `/24`;
the UniFi controller's network list, 2026-12-25) all lie outside ailab's `/23`. The home network owns them (the
`cchifor/home` repo): ailab tooling must not allocate addresses in them. `Lab` (VLAN 3) is the exception: the home
network owns the network, its zone and its rules, and ailab and cloudlab allocate their guests' statics in it, in the
table below.

### Lab statics in the lower half of `192.168.0.0/23` — static allocations (IPAM registry)

**This table is the IPAM registry. Verified against the live estate 2026-09-03** (every ailab
`ipconfig0`/`net0`, plus an ARP/ping sweep of the segment). Allocate from the `free` rows ONLY, and
update this table in the SAME change that allocates the address.

Static reservations are `.2`–`.56`; the **router DHCP pool starts at `.57`** (`192.168.0.57`–`192.168.1.254`).
Applied 2026-12-21 (`gateway.py` plan `e7a1248188c72b276463`, owner order: reserve the addresses for more cloud2 CI
runners). The live lease check found one client in `.53`–`.56`, `mxchip` on `.53`, and the apply acknowledged it
(`--ack-dhcp-leases`): it keeps `.53` until its lease renews, then takes a pool address. It had moved into the pool by
2026-12-25, when `.53` was verified free (see its row). The previous start, `.53`,
was applied on 2026-11-08 (`gateway.py` plan `1255431b5b8215b942fc`); that lease check found no client
on `.52`. `.52` is `relay-worker-1`; see [Relay worker capacity rollout](runbooks/relay-worker-capacity.md).
Until 2026-10-27 the controller's pool actually started at `.50` (this file said `.51`), so it could
lease cloud-ci-11's static `.50`; the edge work moved it to `.52` and took `.51` for the edge VIP
(ADR 0040; the VIP has moved to `Infra` since, see the row of `.51`). From that work's phase P3 the pool
start is asserted by `kubernetes/edge/gateway.yaml` (`just edge-gateway-plan`).

> ⚠️ **Not every address in the pool is free.** Devices that are NOT ailab's lab statics hold addresses
> inside the DHCP pool (`192.168.0.57`–`192.168.1.254` since 2026-12-21; it started at `.52` when this
> was measured) with **no UniFi reservation** (measured 2026-10-27): the QNAP
> `ai-storage` (`.1.225`), the UniFi Cloud Key (`.1.152`, reserved since 2026-12-07, see below),
> Nextcloud (`.0.160`) and the `home-lab` k3s nodes (`.0.131`–`.134`, `.0.187`). Only 15 smart-home
> devices had reservations then. The Cloud Key's below came later, and so did the NVR's (`192.168.0.96`
> from 2026-12-06 until the NVR moved to the Cameras VLAN on 2026-12-25, see below). A lease can collide
> with any of the unreserved ones; the fix is a UniFi fixed-IP reservation per device (open item, owner
> decision). Never allocate a lab static from the pool on the strength of this table alone.

> **UniFi Cloud Key: static + reserved `192.168.1.152`** (since 2026-12-07). A new Cloud Key Gen2 Plus
> with an SSD (MAC `6c:63:f8:14:9c:b3`) replaced the old one (MAC `60:22:32:9d:b8:97`, which took the
> address by DHCP with no reservation) as a restore of its console backup. Every UniFi device informs
> to `http://192.168.1.152:8080/inform`, so the new unit took over the address: it is set static on the
> console and reserved on the controller (`Home`, by MAC). It runs only UniFi Network.
> `kubernetes/edge/gateway.yaml` pins its certificate.

> **UniFi NVR: on the Cameras VLAN, reserved `192.168.40.10`** (since 2026-12-25). The UNVR Gen 2
> (MAC `1c:0b:8b:fe:83:c2`, hostname `UNVR-Gen-2`) runs UniFi Protect and Access, which moved there
> from the Cloud Key on 2026-12-05. It was reserved at `192.168.0.96` on `Home` from 2026-12-06; in
> stage 5 of the home network's work, on 2026-12-25, it moved to the Cameras VLAN (VLAN 40,
> `192.168.40.0/24`) and is reserved there at `192.168.40.10`. `192.168.0.96` is no longer reserved or
> used. Home can reach the Cameras VLAN, but the Cameras VLAN cannot start connections to Home or to the
> gateway's admin ports. Anything in ailab that would reach Protect must use `192.168.40.10`; nothing in
> ailab references the NVR today (a repo grep, 2026-12-25). The reservation is the home network's
> (`cchifor/home`), not ailab's: `kubernetes/edge/gateway.yaml` does not manage client reservations.

> ⚠️ **This LAN is SHARED with the `cloudlab` GPU cluster** (separate Proxmox cluster, separate repo
> `../cloudlab`). Its hosts and LXCs hold `.20`–`.22` and `.26`–`.28` and are **invisible to ailab's
> tooling** — they are not in any ailab config, so an ailab-only scan will report them as free. They
> are NOT. Check both repos before allocating.

| Range / IP | Owner | vmid | Source of truth |
|---|---|---|---|
| `.1` | LAN gateway | — | router |
| `.2 / .3 / .4` | Proxmox hosts `ai-node1/2/3` | — | `inventory/hosts.yml` |
| `.5 / .6` | 🔒 **cloudlab** CI runner VMs `cloud-ci-7/8` (cloud3, fourth and fifth; placed on measured load 2026-09-30, disks on `local-nvme`) | 6107–6108 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.7` | 🔒 **cloudlab** CI runner VM `cloud-ci-12` (cloud3, sixth; placed on measured load 2026-10-04, disk on `local-nvme`) | 6112 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.8`–`.11` | Dev-worker VMs `dev-worker-1..4` — **slot ≠ vmid** since the 2026-09-23 re-slot: `.10` = `dev-worker-3` = vmid 4204, `.11` = `dev-worker-4` = vmid 4205 — **moving in C1 (2026-12-29)** to the same host number on `Lab` (table below); this row keeps the address until the move is verified. `dev-worker-1` (`.8`) and `dev-worker-3` (`.10`) are on `Lab` since 2026-12-30 (#2980), `dev-worker-2` (`.9`) since 2026-12-30 too (#2982), and `dev-worker-4` (`.11`) since 2026-12-30 too (#2989): their Home addresses are held for the undo until released | 4201, 4202, 4204, 4205 | `kubernetes/infra/dev-workers/variables.tf` |
| `.12` | 🔒 **cloudlab** CI runner VM `cloud-ci-13` (cloud3, seventh; 2026-10-04, disk on `local-nvme`) — was `dev-worker-5` until the 2026-09-23 re-slot | 6113 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.13` | Operator VM `dev-operator` — **on `Infra` as `192.168.2.13` since 2026-12-30** (C2, net0 `tag=2` set by hand, `infra_vlan_guests` in `kubernetes/infra/dev-workers/infra-vlan.tf`); `192.168.0.13` is held for the undo until released. (Created as `operator-1`, renamed 2026-12-28 by owner decision; ai-node2; the VM the operator session runs on instead of the owner's workstation). Owner decisions 2026-12-27: this address, vmid 4210 on ai-node2, and retiring the 🔒 **cloudlab** CI runner VM `cloud-ci-9` (6109, cloud2) that held it. `cloud-ci-9` had been quarantined since 2026-11-17 (cloud2's bad RAM), stopped with onboot off, so the address was silent before its destroy. operator-1 was created on 2026-12-27 at 12:08Z, with 6109 stopped and nothing answering ARP for `.13`. cloudlab's apply destroyed VM 6109 at 13:08Z, and since then only operator-1's MAC answers for `.13`. Earlier `dev-worker-6`, retired 2026-09-21. Not a Kubernetes node. At the edge, `192.168.2.13/32` is in the LAN tier (`kubernetes/edge/hostnames.yaml`) and `Infra` is in `admin_sources.exclude`; admitting it to the admin tier is a separate owner decision | 4210 | `kubernetes/infra/dev-workers/variables.tf` |
| `.14`–`.18` | CI runner VMs `ci-runner-1..5` (GitHub + Gitea Actions) — all five on `Lab` since 2026-12-30 (C1), at the same host number (table below). `ci-runner-2` (`.15`) is on `Lab` since 2026-12-30 (#2941), `ci-runner-4` (`.17`) and `ci-runner-5` (`.18`) since 2026-12-30 too (#2949), `ci-runner-1` (`.14`) after the pin's removal (#2953, #2965), and `ci-runner-3` (`.16`) with ai-node3's batch (#2962): their Home addresses are held for the undo until released | 4101–4105 | `kubernetes/infra/runners/variables.tf` |
| `.19` | CI runner VM `ci-runner-6` — on `Lab` since 2026-12-30 (C1, ai-node3's batch, #2962); its Home address is held for the undo until released | 4106 | `kubernetes/infra/runners/variables.tf` |
| `.20 / .21 / .22` | 🔒 **cloudlab** GPU hosts `cloud1/2/3` (bare metal, static) | — | `../cloudlab/inventory/hosts.yml` |
| `.23` | **free** — was CI runner VM `ci-runner-10` (4110, ai-node2), retired by owner decision on 2026-12-27 to make room on ai-node2 for `dev-worker-8` (now `dev-worker-6`). VM 4110 was destroyed on 2026-12-27 at 12:50Z, and its Gitea registration (id 17) was deleted at 12:50Z. At 12:50:17Z nothing answered ping or ARP on `.23`. Not yet checked on the UniFi controller's client list: do that, and the ping and ARP check again, before allocating it. Inside `kubernetes/edge/hostnames.yaml` `admin_sources.exclude` (`.0/27`) | — | — |
| `.24 / .25` | Reviewer VMs `reviewer-1/2` — **on `Lab` since 2026-12-30** (C1, the same host number, table below); this row holds the Home address for the undo until it is released | 4501–4502 | ⚠️ unmanaged — see note below |
| `.26` | 🔒 **cloudlab** LXC `cloud-llm-3` — **moving in C2 (planned 2026-12-31)** to the same host number on `Infra` (`192.168.2.26`, net0 `tag=2`; nothing answered there by ping or ARP on 2026-12-30 at 23:25Z); this row keeps the address until the move is verified, then holds it for the undo until released | 5101 | `../cloudlab/README.md` |
| `.27 / .28` | 🔒 **cloudlab** LXCs `cloud-exec-1/2` — **moving in C2 (planned 2026-12-31)** to the same host numbers on `Infra` (`192.168.2.27` / `192.168.2.28`, net0 `tag=2`; nothing answered on either by ping or ARP on 2026-12-30 at 23:25Z); this row keeps each address until its move is verified, then holds it for the undo until released | 5102–5103 | `../cloudlab/kubernetes/infra/executor-lxc/variables.tf` |
| `.29` | 🔒 **cloudlab** CI runner VM `cloud-ci-6` (cloud1; quarantined 2026-09-24 for cloud1's bad RAM, #848; REBUILT 2026-10-12 at 12 GiB / 6 vCPU after its 8 bad pages were retired) — was `ci-runner-7`, retired 2026-09-16 | 6106 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.30` | 🔒 **cloudlab** CI runner VM `cloud-ci-5` (cloud3, third; the sizing gate was met 2026-09-23: 195 GiB available with two runners at ceiling) — was `ci-runner-8`, retired 2026-09-12 | 6105 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.31` | CI runner VM `ci-runner-9` (moved off `.22` on 2026-09-03; moved ai-node2→ai-node1 on 2026-09-07; moved ai-node1→ai-node3 on 2026-11-26; pinned 14 GiB, 60 MiB/s write cap) — on `Lab` since 2026-12-30 (C1, ai-node3's batch, #2962); its Home address is held for the undo until released | 4109 | `kubernetes/infra/runners/variables.tf` |
| `.32 / .33` | 🔒 **cloudlab** CI runner VMs `cloud-ci-1/2` (cloud1, opportunistic Gitea Actions runners — online only while the cloud cluster is up; ADR 0032) | 6101–6102 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.34 / .35` | 🔒 **cloudlab** CI runner VMs `cloud-ci-3/4` (cloud3, same) — cloudlab's unbuilt Talos-GPU-worker spec had pencilled `.32`–`.34`; it re-reserves elsewhere when built | 6103–6104 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.36` | OCI registry LXC `ai-registry` — **on `Infra` as `192.168.2.36` since 2026-12-30** (C2, net0 `tag=2`); `192.168.0.36` is held for the undo until released | 5005 (ai-node3, since 2026-11-21; the old CT 5004 was destroyed 2026-11-22) | `kubernetes/infra/registry-lxc/variables.tf` (`registry_lxc_n3`) |
| `.37` | 🔒 **cloudlab** CI runner VM `cloud-ci-14` (cloud1, 12 GiB / 6 vCPU; 2026-10-12) — was Talos env-node `talos-env-node-1` (4401), retired with the test-env pool (ADR 0037) | 6114 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.38` | 🔒 **cloudlab** Windows 11 Pro VM `constantin-win-01` (renamed from `cloud-win-1` 2026-09-30; cloud3; RDP + key-only SSH; admin credential `af/estate/cloudlab-win11`; allocated 2026-09-30). The guest sets the address itself — no cloud-init — from `guest.json` | 6201 | `../cloudlab/kubernetes/infra/windows-vm/guest.json` |
| `.39` | 🔒 **cloudlab** CI runner VM `cloud-ci-15` (cloud1, 12 GiB / 6 vCPU; 2026-10-12) — was reserved for `talos-env-node-2` (#835, never built), released with the test-env pool (ADR 0037) | 6115 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.40` | Talos control-plane VIP (k8s API `:6443`) | — | `kubernetes/infra/variables.tf` |
| `.41 / .42 / .43` | Talos control-plane VMs `talos-cp1/2/3` | 4001–4003 | `kubernetes/infra/variables.tf` |
| `.44` | 🔒 **cloudlab** CI runner VM `cloud-ci-10` (cloud2, second; 2026-10-04; 12 GiB since its drained restart on 2026-12-27) — was AI LLM LXC `ai-llm-1` (5001), destroyed 2026-10-02 | 6110 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.45 / .46` | Dev-worker VMs `dev-worker-5` / `dev-worker-6` (2026-12-27, created as `dev-worker-7` / `dev-worker-8` and renamed 2026-12-28 by owner decision; vmids 4207 / 4208, ai-node1 / ai-node2). Until then they were the AI LLM LXCs `ai-llm-2/3` (5002–5003), **released 2026-12-08** (ADR 0044) and reserved until 2027-01-07 for a rollback rebuild; **the owner ended that window on 2026-12-27**, and `dev-worker-8` was created only after `ci-runner-10` left ai-node2 (dev-worker-7 at 13:01Z, dev-worker-8 at 13:02Z). Both were already in `kubernetes/edge/hostnames.yaml` `admin_sources.exclude` (`.32/28`) — **moving in C1 (2026-12-29)** to the same host number on `Lab` (table below); this row keeps the address until the move is verified. `dev-worker-5` (`.45`, the dev-worker canary) is on `Lab` since 2026-12-30 (#2968), and `dev-worker-6` (`.46`) since 2026-12-30 too (#2993): their Home addresses are held for the undo until released | 4207, 4208 | `kubernetes/infra/dev-workers/variables.tf` |
| `.47 / .48 / .49` | Talos agent-node VMs `agent-node-1/2/3` (ADR 0019) | 4301–4303 | `kubernetes/infra/agent-nodes/variables.tf` |
| `.50` | 🔒 **cloudlab** CI runner VM `cloud-ci-11` (cloud2, third; 2026-10-04, disk on `local-nvme`; 12 GiB since its drained restart on 2026-12-27) | 6111 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.51` | reserved: the edge's former address, reserved 2026-10-27 for MetalLB pool `edge` (ADR 0040). The **edge ingress VIP** is `192.168.2.51` on `Infra`, the same host number (C2; pool `edge-infra`; `docs/runbooks/edge-ingress.md`, "Where things are"). This row goes free only with the change that removes pool `edge` | — | `kubernetes/apps/infrastructure/metallb-config/`, `kubernetes/edge/hostnames.yaml` |
| `.52` | Talos relay-worker node `relay-worker-1` (ai-node3; the dedicated Relay worker pool, #1676). Provisioned 2026-11-08 after the DHCP pool start moved to `.53`. Its pod and VM egress is SNATed to this address, so it is in `kubernetes/edge/hostnames.yaml` `trusted_sources.exclude` like every Talos node | 4304 | `kubernetes/infra/agent-nodes/relay-workers.tf` (opt-in, gitignored `relay-workers.tfvars`) |
| `.53` | **free** — verified 2026-12-25 (about 21:27Z) on the UniFi controller's client list and by a ping and ARP check: no reservation, no client listed, no DNS record, no ping answer. It left the DHCP pool on 2026-12-21 while a home device (`mxchip`) still held a lease on it; that device has since moved into the pool. Like the rest of the lab statics block, `.53` is in `kubernetes/edge/hostnames.yaml` `admin_sources.exclude` (added by #2701 while it is free, as `.54`–`.56` were when they were reserved; merged 2026-12-25 23:21Z, and the `edge-proxy` pods ran the rendered config by about 23:27Z), so the edge never treats it as an admin source. Re-checked 2026-12-27: still no ping or ARP answer, and in no MetalLB pool. A Kubernetes node allocated here also goes into `trusted_sources.exclude` (the rule below the table). | — | — |
| `.54` | 🔒 **cloudlab** CI runner VM `cloud-ci-16` (cloud2, fourth; 2026-12-26, 12 GiB / 8 vCPU, 300 GB on `local-nvme`; reserved 2026-12-21 in the CI capacity report). CI runners run PR code, so it is in `kubernetes/edge/hostnames.yaml` `admin_sources.exclude` (added with the reservation) | 6116 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.55` | 🔒 **cloudlab** CI runner VM `cloud-ci-17` (cloud2, fifth; 2026-12-26, as `cloud-ci-16`) | 6117 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.56` | 🔒 **cloudlab** CI runner VM `cloud-ci-18` (cloud2, sixth; created **stopped** 2026-12-26, as `cloud-ci-16`; it starts once both `cloud-ci-10` and `cloud-ci-11` have shrunk to 12 GiB, which both did on 2026-12-27; ADR 0032 amendment 2026-12-26, points 2 and 4). The address is allocated: the VM's cloud-init holds it | 6118 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.57`–`.1.254` | router DHCP pool (see the warning above: it also holds unreserved non-lab devices) | — | UniFi controller (`kubernetes/edge/gateway.yaml` from P3) |

**Free static space: the rows marked free above** (`.53` was verified free on 2026-12-25 on the UniFi controller's
client list and by a ping and ARP check; see its row. `.23` has been free since VM 4110's destroy on 2026-12-27; see its row). Before that there was none from 2026-10-12 (`.45`/`.46`, released 2026-12-08 by ADR 0044, stayed reserved until the owner ended its rollback window on 2026-12-27, the day they went to `dev-worker-7`/`8`), when `.37`/`.39` went to the cloud1 CI runners
`cloud-ci-14`/`15` (they had been released 2026-10-10 with the test-env pool, ADR 0037). Before
that there was none since 2026-10-04, when the last five — `.7`, `.12`, `.13`, `.44`, `.50` — went to the
cloudlab CI runner VMs `cloud-ci-9..13`; `.29`, `.30` and `.32`–`.35` went to cloud runners on
2026-09-23, `.5`/`.6` on 2026-09-30, and `.38` to the cloudlab Windows VM `constantin-win-01` on
2026-09-30. `.52` came from a pool shrink on 2026-11-08 (`relay-worker-1`), and `.53`–`.56` from another on
2026-12-21 (`.54`–`.56` reserved for cloud2 CI runners, allocated to `cloud-ci-16/17/18` on 2026-12-26; `.53` stayed held by a home device's lease until it was
verified free on 2026-12-25). After the free rows, the next static address needs either a release (a retired guest's row going back to free) or another deliberate shrink of the
router's DHCP pool — never an address from `.57`+ while the router can still lease it. A Kubernetes
node's address also goes into `kubernetes/edge/hostnames.yaml` `trusted_sources.exclude` in the same
change: above `.51` the edge would otherwise treat its pods as an admin source. Any other static above `.51`
that is not a person's device (a CI runner, a dev-worker, any guest that runs agent- or PR-written code) goes
into `admin_sources.exclude` in the same change, for the same reason.

> **Keep all lab static IPs inside `.2`–`.56`.** The DHCP pool starts at `.57` (applied 2026-12-21), so anything `.57`+
> can be leased to a random client — exactly the collision that pushed the AI LXCs off `.51`–`.53`
> into the static block (the retired `kubernetes/infra/ai-lxc/variables.tf`).

### Lab (VLAN 3) `192.168.3.0/24` — static allocations (IPAM registry)

**This table is the IPAM registry for `Lab`.** Written 2026-12-29 for C1, from the Home table above and the C1
decisions; nothing in it is verified on the live network yet. Allocate from the `free` rows ONLY, and update this
table in the SAME change that allocates the address.

Rules:

- **Same host number.** A guest that moves from `Home` keeps its host number: `192.168.0.N` → `192.168.3.N`. So a
  host number that belongs to a machine staying on `Home` stays **unused** here (`reserved`), and C2 later takes the
  infrastructure among them to `192.168.2.N` on `Infra`.
- **The Home row keeps its address until the move is verified.** A guest marked "moving in C1" holds both rows
  until its per-guest check passes (`docs/runbooks/dev-workers.md`, "VLAN move (C1)"); then its Home row goes back
  to free, in its own change. The undo is the guest's old NIC tag, `ipconfig0` and netplan, which needs the Home
  address still free.
- **Three edits per guest** (the `ipconfig0` drift note below): the guest's netplan, the tofu variable (the guest's
  name added to its module's `lab_vlan_guests`, `lab-vlan.tf`, by its own PR; the entry keeps its Home address, from
  which the module takes the host number), and the
  Proxmox `ipconfig0` with `--name`, plus the NIC tag `tag=3`, which comes from a `tofu apply -target` on that one
  guest with the guest stopped (by hand only on the reviewers, which are in no state). Prefix `/24`, gateway `192.168.3.1`: never the
  `/23` of `Home` (on `192.168.3.N` a `/23` makes `192.168.2.0/24`, `Infra`, look on-link).
- **Every Lab address is out of the edge admin tier**: `192.168.3.0/24` is in `admin_sources.exclude` as a whole,
  and `scripts/edge/render.py` refuses the registry if it is not. Nothing per address is needed there.
- No Proxmox host gets an address on `Lab`.

| Range / IP | Owner | vmid | Source of truth |
|---|---|---|---|
| `.1` | Lab gateway and DNS (the UXG). Its local DNS records are site-wide, so `*.chifor.me` answers the edge VIP `192.168.2.51` here too (check on a guest: `getent hosts git.chifor.me`) | — | UniFi controller (`cchifor/home`) |
| `.2 / .3 / .4` | reserved: Proxmox hosts `ai-node1/2/3` stay on `Home` | — | — |
| `.5 / .6 / .7` | 🔒 **cloudlab** `cloud-ci-7/8/12` (cloud3) — on `Lab` since 2026-12-30 (C1, cloud3's batch, cloudlab #81); their Home addresses are held for the undo until released | 6107, 6108, 6112 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.8`–`.11` | Dev-worker VMs `dev-worker-1..4` — **moving in C1 (2026-12-29)**; slot ≠ vmid as on `Home`; `dev-worker-1` (`.8`) and `dev-worker-3` (`.10`) on `Lab` since 2026-12-30 (#2980), `dev-worker-2` (`.9`) since 2026-12-30 (#2982), `dev-worker-4` (`.11`) since 2026-12-30 (#2989) | 4201, 4202, 4204, 4205 | `kubernetes/infra/dev-workers/variables.tf` |
| `.12` | 🔒 **cloudlab** `cloud-ci-13` (cloud3) — on `Lab` since 2026-12-30 (C1, cloudlab #81); its Home `.12` is held for the undo until released | 6113 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.13` | reserved: `dev-operator` is never on `Lab` (decision 2026-12-29); it is on `Infra` as `192.168.2.13` since C2 | — | — |
| `.14`–`.18` | CI runner VMs `ci-runner-1..5` — all five on `Lab` since 2026-12-30 (C1); `ci-runner-2` (`.15`, 4102), the ailab canary, is on `Lab` since 2026-12-30 (#2941), and `ci-runner-4` (`.17`, 4104) and `ci-runner-5` (`.18`, 4105) since 2026-12-30 too, in one batch (#2949), `ci-runner-1` (`.14`, 4101) after the pin's removal (#2953, #2965), and `ci-runner-3` (`.16`, 4103) with ai-node3's batch (#2962). The canary is not `ci-runner-1`: `.14` was the dsh validator pin (its role asserted `192.168.0.14`), so `ci-runner-1` moved together with the pin's removal (`docs/runbooks/dev-workers.md`, "VLAN move (C1)") | 4101–4105 | `kubernetes/infra/runners/variables.tf` |
| `.19` | CI runner VM `ci-runner-6` — on `Lab` since 2026-12-30 (C1, ai-node3's batch, #2962) | 4106 | `kubernetes/infra/runners/variables.tf` |
| `.20 / .21 / .22` | reserved: 🔒 **cloudlab** GPU hosts `cloud1/2/3` stay on `Home` | — | — |
| `.23` | **free** (free on `Home` too) | — | — |
| `.24 / .25` | Reviewer VMs `reviewer-1/2` — on `Lab` since 2026-12-30 (C1: `reviewer-2` 21:43Z, `reviewer-1` 21:45Z; net0 `tag=3` set by hand, as they are in no tofu state, see "VMs not managed by OpenTofu") | 4501–4502 | ⚠️ unmanaged; `kubernetes/infra/reviewers/variables.tf` declares them, `lab-vlan.tf` lists both |
| `.26 / .27 / .28` | reserved: 🔒 **cloudlab** LXCs `cloud-llm-3`, `cloud-exec-1/2` move to `Infra` in C2, not to `Lab` (model servers: infrastructure) | — | — |
| `.29 / .30` | 🔒 **cloudlab** `cloud-ci-6/5` (cloud1 / cloud3) — on `Lab` since 2026-12-30 (C1: `.30` cloudlab #81, `.29` cloudlab #82); their Home addresses are held for the undo until released | 6106, 6105 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.31` | CI runner VM `ci-runner-9` — on `Lab` since 2026-12-30 (C1, ai-node3's batch, #2962) | 4109 | `kubernetes/infra/runners/variables.tf` |
| `.32`–`.35` | 🔒 **cloudlab** `cloud-ci-1/2/3/4` — on `Lab` since 2026-12-30 (C1: `.32` cloudlab #82 and `.33` cloudlab #80, cloud1; `.34 / .35` cloudlab #81, cloud3); their Home addresses are held for the undo until released | 6101–6104 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.36` | reserved: the OCI registry LXC `ai-registry` stays on `Home` | — | — |
| `.37` | 🔒 **cloudlab** `cloud-ci-14` (cloud1) — on `Lab` since 2026-12-30 (C1, cloud1's first step, cloudlab #80); its Home `.37` is held for the undo until released | 6114 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.38` | reserved: `constantin-win-01` stays on `Home` (decision 2026-12-29) | — | — |
| `.39` | 🔒 **cloudlab** `cloud-ci-15` (cloud1) — on `Lab` since 2026-12-30 (C1, cloudlab #80); its Home `.39` is held for the undo until released | 6115 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.40`–`.43` | reserved: the Talos VIP and control planes stay on `Home` | — | — |
| `.44` | 🔒 **cloudlab** `cloud-ci-10` (cloud2) — on `Lab` since 2026-12-30 (C1, cloud2's batch, cloudlab #79); its Home `.44` is held for the undo until released | 6110 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.45 / .46` | Dev-worker VMs `dev-worker-5` / `dev-worker-6` — **moving in C1 (2026-12-29)**; `dev-worker-5` on `Lab` since 2026-12-30 (#2968, the dev-worker canary), `dev-worker-6` since 2026-12-30 (#2993) | 4207 / 4208 | `kubernetes/infra/dev-workers/variables.tf` |
| `.47 / .48 / .49` | reserved: the Talos agent nodes stay on `Home` | — | — |
| `.50` | 🔒 **cloudlab** `cloud-ci-11` (cloud2) — on `Lab` since 2026-12-30 (C1, cloudlab #79); its Home `.50` is held for the undo until released | 6111 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.51` | reserved: the edge VIP's host number, which is `192.168.2.51` on `Infra` | — | — |
| `.52` | reserved: `relay-worker-1` stays on `Home` (decision 2026-12-29) | — | — |
| `.53` | **free** (free on `Home` too) | — | — |
| `.54 / .55 / .56` | 🔒 **cloudlab** `cloud-ci-16/17/18` (cloud2) — on `Lab`: `.56` since 2026-12-29 (its first boot, cloudlab #78), `.54` and `.55` since 2026-12-30 (cloudlab #79); their Home addresses are held for the undo until released | 6116–6118 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.57`–`.199` | **free**, except `.141`–`.143` and `.190`: reserved for the `home-lab` claude workers if they move (the `homelab` repo; owner open) | — | — |
| `.200`–`.239` | **free** statics | — | — |
| `.240`–`.250` | Lab DHCP pool, for a test VM and for recovery. No moved guest uses it | — | UniFi controller (`cchifor/home`) |

### WAN port forwards (UniFi UXG)

The two Nextcloud forwards were verified on the controller 2026-10-27, the 443 forward with its present target
2026-12-30. The 443 forward is the edge reconciler's (`just edge-gateway-plan`, ADR 0040; its ID is recorded in
`kubernetes/edge/gateway-state.yaml`). The reconciler never touches the other two, which are not ailab's.

| WAN port | Target | Owner |
|---|---|---|
| 443/tcp | `192.168.2.51:443` (edge VIP) | ailab edge, `ailab-edge-https` |
| 9443 | `192.168.0.160:443` | Nextcloud (`nextcloud`, not ailab) |
| 80 | `192.168.0.160:80` | Nextcloud (`nextcloud-http`, not ailab) |

Removed 2026-10-27 because nothing answered at their targets, both inside the DHCP pool: 443 ->
`.250` (`k8s`) and 22 -> `.68` (`git`).

#### ⚠️ VMs not managed by OpenTofu

`reviewer-1/2` (4501–4502) are **running but tracked in no tofu state**. They were created
out-of-band, so `tofu plan` cannot see their addresses and will not warn when a managed module is
given one of them. Until they are imported, this table is their only record — treat it as
load-bearing.

> **ADOPTED 2026-09-21, RETIRED 2026-10-10:** `talos-env-node-1` (4401, `.37`) was listed here as
> unmanaged until it was imported into `kubernetes/infra/env-pool`; that module and the VM were
> removed with the test-env pool (ADR 0037).

> **CORRECTED 2026-09-16:** `ci-runner-6..10` were listed here as unmanaged. They were IMPORTED on
> 2026-09-07 and are in `terraform.tfstate` (serial 43), so that claim had been wrong for nine days.
> Every remaining CI runner is under `kubernetes/infra/runners` management; retire one by removing
> its map entry and applying, never with `qm destroy`, which would drift state.

#### ⚠️ `ipconfig0` drift is invisible to `tofu plan`

Both VM modules set `lifecycle { ignore_changes = [initialization] }`, because cloud-init only
applies at first boot and the live IPs were later renumbered **in-guest** (netplan). The consequence
bit this estate on 2026-09-03: the runners/dev-workers were renumbered in-guest to `.8`–`.18` and the
tofu variables were updated to match, but the Proxmox `ipconfig0` metadata still held the ORIGINAL
allocation (`.47/.48/.49`, `.33/.34`, `.37`–`.39`, `.5`–`.7`). Those addresses were then handed to the
ADR 0019 agent-nodes and to `talos-env-node-1` — so any reboot of a runner or dev-worker would have
re-applied cloud-init and collided with a live Talos k8s member. `ipconfig0` was corrected to match
the live/declared IPs on 2026-09-03.

**When you renumber a guest in-place, change it in THREE places:** the guest (netplan), the tofu
variable, and the Proxmox `ipconfig0` (`qm set <vmid> --ipconfig0 gw=…,ip=…/24` then
`qm cloudinit update <vmid>`). Verify with:

```sh
# every declared ailab address (VM + LXC), duplicates flagged.
# Run on any ai-node: /etc/pve is cluster-shared.
pvesh get /cluster/resources --type vm --output-format json |
  python3 -c "import sys,json;[print(r['vmid'],r.get('name')) for r in json.load(sys.stdin)]"

# declared vs ACTUALLY running (the drift that caused the 2026-09-03 collisions)
qm config <vmid> | grep ipconfig0      # what cloud-init will apply on next boot
qm agent <vmid> network-get-interfaces # what the guest is using right now

# remember the OTHER cluster on this LAN
grep -rn ip= ../cloudlab/kubernetes/infra/*/variables.tf ../cloudlab/inventory/hosts.yml
```

## Relay agent VNets (Proxmox SDN) — `10.66.1.0/24`, `10.66.2.0/24`, `10.66.3.0/24`

**`10.66.1.0/24` is ALLOCATED to `ai-node3` (2026-12-25); `10.66.2.0/24` and `10.66.3.0/24` are RESERVED. Nothing
is applied yet.** One Proxmox SDN Simple zone, one VNet and one `/24` per Proxmox host, for the Relay agent VMs
(relay #1051; `docs/runbooks/relay-agent-sdn.md`). Only `ai-node3` gets its VNet in the first version (owner
decision D21); the other two are reserved now because the hosts' outer firewall table is one file that names all
three. The number in a zone's or VNet's name is the host's; the third octet of the `/24` is not.
Each `/24` exists only on its host: the host is the gateway, serves DHCP and DNS on
the gateway address (its own service with dnsmasq, on the VNet interface only, never on `vmbr0`; every VMID has
one fixed address of the range) and rewrites agent traffic
to its own LAN address on the way out (SNAT). These networks never appear on the LAN, take no LAN
address and need no change on the UXG or a switch. Agents on a host reach the edge as that host's LAN
address (`.2`, `.3` or `.4`).

The machine-readable copy is `kubernetes/infra/relay-agent-sdn/vnets.yaml`, and every reader takes the
values from there. Change both in one pull request; `scripts/tests/test_relay_agent_network.py` fails if
a row here disagrees with that file, or if that file marks a host `apply` whose row here is not `ALLOCATED`.

| Network | Purpose | Zone / VNet (bridge on the host) | Gateway | DHCP range | State |
|---|---|---|---|---|---|
| `10.66.1.0/24` | Relay agent VNet on `ai-node3` | `agentz3` / `agentv3` | `10.66.1.1` | `10.66.1.100`–`10.66.1.220` | ALLOCATED 2026-12-25 for R0, not applied |
| `10.66.2.0/24` | Relay agent VNet on `ai-node1` | `agentz1` / `agentv1` | `10.66.2.1` | `10.66.2.100`–`10.66.2.220` | reserved, not applied |
| `10.66.3.0/24` | Relay agent VNet on `ai-node2` | `agentz2` / `agentv2` | `10.66.3.1` | `10.66.3.100`–`10.66.3.220` | reserved, not applied |

**These VMIDs are RESERVED for them, on every node: `9100`–`9199` (agent VMs), `9200`–`9219` (image build and test
VMs) and `9300` (the template).** Relay's provider gives them out itself and takes a guest it finds there for its
own, so nothing else may use one: no OpenTofu module, no playbook, nobody in the UI. The UI proposes
`100`–`3999` once the owner bootstrap has set the cluster's next-id range. The numbers come from
`kubernetes/infra/relay-agent-identity/identity.yaml`; `scripts/tests/test_relay_agent_identity.py` fails when another
file of this repository writes one of them as a VMID.

**The check behind the allocation: `10.66.0.0/16` is used nowhere.** Done by the estate operator on 2026-12-25,
read-only, before the row was written:

| Where | Result |
|---|---|
| UniFi, a full controller snapshot of 2026-12-25 | networks: all inside `192.168.0.0/16`; static routes: none; VPN networks: none; Teleport and Site Magic: off. The only `10.x` value is `10.0.0.0/8` in the built-in guest and hotspot deny rules: a match, not an address in use |
| Both repositories, `ailab` (`main`) and `cloudlab` | no `10.66.` anywhere |
| All seven Proxmox hosts (`ai-node1`–`3`, `cloud1`–`3`, `pve` at `.185`): live addresses and routes | none, and no SDN configuration under `/etc/pve/sdn` |

What keeps checking it afterwards:

- **In this repository**, by the test above on every change: no overlap with `192.168.0.0/23`, any UniFi
  VLAN above, the storage links (`10.55.0.0/24`, `10.55.1.0/24`), the Docker pool inside dev-workers and
  agent VMs (`10.251.0.0/16`), the pod CIDR and the service CIDR (below), or each other. The test reads
  each of them from the file that owns it.
- **On the hosts**, by the owner bootstrap's preflight, before any credential for this work exists: the
  corosync ring networks, and every address, route and SDN object the three hosts carry
  (`docs/runbooks/relay-agent-bootstrap.md`). Nobody copies those into a file.
- A new network on the UniFi controller or in the `cloudlab` repository must stay out of `10.66.0.0/16`; this
  table is where the person who adds one looks.

## Kubernetes cluster networks (Talos + Cilium)

These are **internal to the cluster** and never appear on the LAN. Both are set at Talos cluster
creation and cannot be changed without rebuilding the cluster.

| Network | Purpose | Source of truth |
|---|---|---|
| `10.244.0.0/16` | **Pod** CIDR (`kube-controller-manager --cluster-cidr`) | Talos machine config |
| `10.96.0.0/12` | **Service / ClusterIP** CIDR (`kube-apiserver --service-cluster-ip-range`) | Talos machine config |

### Service ClusterIP range

`10.96.0.0/12` spans **`10.96.0.0`–`10.111.255.255`**. Every Service ClusterIP in the cluster is
allocated from it by the apiserver.

> **Do not hand out a ClusterIP by picking one.** The AgentForge brokers were the estate's only
> Services that pinned `spec.clusterIP` (and the CP's reserved `10.96.0.192/26` pool), and they were
> retired on 2026-10-31 (ADR 0041). If a Service ever needs a pinned address again, create it
> **without** `clusterIP`, let the apiserver allocate, then pin the address it chose. An invented one
> must fall inside `10.96.0.0/12` and must not collide with a live allocation; the apiserver rejects
> both, leaving the Service uncreated.

**Pinned ClusterIPs (reserved).** Relay researcher workers resolve their Relay, Router and candidate
journal names through measured `hostAliases` (owner decision G3, relay#277), so these Services need
addresses that exist before the Service does. They are chosen from the static band `10.96.0.0/24`
(the first 256 addresses of a /12, which the apiserver's dynamic allocator leaves for static
assignment and uses only when the rest is exhausted). Changing one is a new Relay binding and a
re-qualification, not an edit. Before a manifest that creates one is included, the operator lists
who holds the three addresses (read-only):
`kubectl --context admin@ai get svc -A -o jsonpath='{range .items[*]}{.metadata.namespace}/{.metadata.name} {.spec.clusterIP}{"\n"}{end}' | grep -E ' 10\.96\.0\.4[0-2]$'`
Every printed line must be that address's own Service from the table below (one already created);
any other Service on one of them is a collision, and the address being created must print nothing.
`clusterIP` is immutable: a Service of the table that already exists on ANOTHER address (this grep does
not show it; `kubectl get svc -n <namespace> <name>` does) keeps it until it is deleted and created
again from the pinned manifest.

| ClusterIP | Service | Source | Owner | Released when |
|---|---|---|---|---|
| `10.96.0.1` | `default/kubernetes` | apiserver (first address) | Kubernetes | never |
| `10.96.0.10` | `kube-system/kube-dns` | Talos | Talos | never |
| `10.96.0.40` | `relay-internal-tls/relay-hub-tls` (`relay.chifor.me` for workers) | `kubernetes/apps/relay-internal-tls/terminators.yaml` (Flux `relay-internal-tls`, since installation step Q3) | ailab operator | the terminators are retired, or `hub` leaves the binding's `hostAliases` |
| `10.96.0.41` | `relay-internal-tls/relay-router-tls` (`router.chifor.me` for workers) | `kubernetes/apps/relay-internal-tls/terminators.yaml` (Flux `relay-internal-tls`, since installation step Q3) | ailab operator | the terminators are retired, or `router` leaves the binding's `hostAliases` |
| `10.96.0.42` | `relay-candidate-journal/relay-candidate-journal` (RETIRED 2026-11-22) | none: the Flux `relay-candidate-journal` Kustomization and its overlay were removed (owner decision, ailab #1753 comment 136889); the staged `kubernetes/optional/relay-candidate-journal/render.py` still emits this Service | ailab operator | still RESERVED, never reassigned, while the staged render.py or the installation binding's `hostAliases.candidateJournal` names it |

**Exception record for `10.96.0.40`-`.42`.** These three are an exception to "do not hand out a
ClusterIP by picking one" above. The owner approved it on 2026-11-15 (relay#277: decision record in
comment 123028, approval in comment 123063), word for word: "candidate-only alias
`relay-candidate-journal.relay-candidate-journal.svc -> 10.96.0.42`, TCP 8443, plus the documented
ClusterIP-pinning exception for 10.96.0.40-42". Owner: the ailab operator, who keeps the three
addresses free until their Services exist, repeats the collision check at apply time and fails closed
if a Service gets a different ClusterIP (step Q2 of `docs/runbooks/relay-researcher-installation.md`),
and releases them. Release, at the trigger in the table: one PR removes the Service's source and its
row here. All three Services are Flux-owned (`prune: true`), so Flux deletes the Service once that PR
merges; deleting it by hand earlier releases nothing, because Flux creates it again until its source is
gone. The address is free once `kubectl get svc` no longer lists it. Each address goes on its own
trigger: releasing `.42` leaves `.40` and `.41` in place.

## Dedicated storage fabric — `10.55.0.0/24`

> ⚠️ **The /30 design below was the original plan and was NOT realized.** Live reality (verified; source of
> truth `inventory/hosts.yml`): the QNAP bridges both TB ports into `tbtbr0`, so node1/node2 share a **flat
> `10.55.0.0/24`** (`10.55.0.1`/`10.55.0.2` → `10.55.0.254`); **node3** is on a separate `10.55.1.0/24` via
> a **Thunderbolt→10GbE** adapter (Ubiquiti UACC, AQC113/`atlantic` → `enp99s0`), DIRECT to QNAP eth1
> (`10.55.1.9` → `.254` via `10.55.1.254`), MTU 1500 (jumbo-capable; bump to 9000 once QNAP eth1 is set).
> See ADR 0003 (superseded) + ADR 0011.

Point-to-point **/30s**, one per physical link. This honestly models the topology: the TB
links are point-to-point cables, **not** a switched fabric, so a flat /24 would not give
any-to-any reachability. Storage traffic is kept off both LANs.

| Link | Host iface (renamed) | Host IP /30 | QNAP iface | QNAP IP /30 | MTU |
|---|---|---|---|---|---|
| **L1** ai-node1 ↔ QNAP **TB#1** | `en05` | `10.55.0.1` | T2E port A | `10.55.0.2` | 4000 |
| **L2** ai-node2 ↔ QNAP **TB#2** | `en05` | `10.55.0.5` | T2E port B ⚠ | `10.55.0.6` | 4000 |
| **L3** ai-node3 ↔ QNAP **10GbE** | `enstor` | `10.55.0.9` | 10GbE (eth) | `10.55.0.10` | 1500 → 9000* |

\* Node3 link is now a **Thunderbolt→10GbE** adapter (Ubiquiti UACC, AQC113/`atlantic`, 10 Gbps),
DIRECT to QNAP eth1 — superseding the earlier temporary USB→2.5GbE adapter. The adapter needs the
Thunderbolt/USB4 PCIe-tunnel boot params to enumerate — codified in `ansible/host_vars/ai-node3.yml`
(`pve_grub_cmdline_linux_default`).

\*\* **Measured (fio, 2026-06-17):** node3 **write 1171 MB/s** (full 10G, ~4× the old 2.5GbE);
**read ~300 MB/s** (≈ old 2.5G) — asymmetric. `irqbalance` (via `pve_base`) is enabled; **jumbo MTU 9000
was tested and REVERTED to 1500** (it gave no benefit on the production mount). The production read is
~300 MB/s regardless of MTU because: (a) the PVE NFS mount uses the QNAP **service IP** (`10.55.0.254`) over a *single* NFSv4.0 TCP
connection the Linux client pins at MSS 1448 (one transport per server) → all read RX on one queue/core;
(b) even tuned to the max (mount via the direct eth1 IP `10.55.1.254` → jumbo MSS 8948 + `nconnect=8`,
9 conns) reads only reach ~450–600 MB/s — the **QNAP eth1 TX side** is the real ceiling (its eth1 RX is
fast: writes hit 1171). So node3 reads can't saturate 10G; the lever that helps is **`nconnect`** on the
`qnap-nfs` mount (cluster-wide remount). Impact is low: writes are full 10G and host NFS reads are rare
(k8s CSI is a separate Talos-mounted path; cp3 is the affinity-steered slow tier).

⚠ QNAP documents a known driver issue with T2E on **Thunderbolt port 2** — validate both
ports; if port 2 is flaky, swap cabling so the two TB nodes use port 1 + the most stable
port, or move node2 to 10GbE and re-plan.

### Single mount target — `10.55.0.254`

So the Proxmox cluster (and later K8s) can use **one** storage address while each node's
traffic still pins to its own fast link:

- QNAP binds a service IP **`10.55.0.254/32`** (alias on a virtual/loopback interface).
- Each node has a static route: `10.55.0.254/32 via <QNAP /30 IP on that node's link>`
  (node1 → via `10.55.0.2`, node2 → via `10.55.0.6`, node3 → via `10.55.0.10`).
- QNAP's return path to each node is the directly-connected /30 (no extra routes needed).

Proxmox NFS storage then uses `server=10.55.0.254`, shared cluster-wide, each node pinned to
its link. Node routes are applied by Ansible (`storage_net` role); the QNAP alias/route is a
runbook step (`docs/runbooks/qnap-storage-setup.md`).

**Fallback** (if QuTS hero can't bind the alias cleanly): register NFS over the QNAP LAN IP
`192.168.1.225` (works cluster-wide, slower, shared with mgmt) and/or per-node-restricted
Proxmox storage entries on the per-link QNAP IPs.

## Node ↔ cable mapping (CONFIRMED by discovery 2026-06-14)

| Node | Mgmt IP | Storage link | Current kernel name | Key id |
|---|---|---|---|---|
| `ai-node1` | 192.168.0.2 | Thunderbolt → QNAP | `thunderbolt0` | USB4 router `pci-0000:c7:00.6` |
| `ai-node2` | 192.168.0.3 | Thunderbolt → QNAP | `thunderbolt0` | USB4 router `pci-0000:c7:00.6` |
| `ai-node3` | 192.168.0.4 | Thunderbolt→10GbE → QNAP eth1 (direct) | `enp99s0` | AQC113 (`atlantic`); TB boot params req'd |

The QNAP enumerates over Thunderbolt on both TB nodes (`thunderbolt 1-2: … Intel Corp. ai-storage`)
and a `thunderbolt-net` netdev already exists — so Linux↔QNAP T2E is viable; we just assign IPs.

## Firewall / routing notes

- No routing needed *between* the storage /30s (hub-spoke; each node only talks to the QNAP).
- Keep NFS/iSCSI bound to the storage interfaces on the QNAP where possible.
- Management (SSH/API) stays on `192.168.0.x` / `192.168.1.x`.
