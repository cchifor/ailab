# Network plan (authoritative)

This file is the human-readable source of truth; the machine-readable copy lives in
`inventory/hosts.yml` (consumed by Ansible) and `tofu/terraform.tfvars` (consumed by OpenTofu).
Keep them in sync.

## Existing networks

| Network | Purpose | Notes |
|---|---|---|
| `192.168.0.0/23` | UniFi network `Home` (gateway `.0.1`, a UniFi UXG) | ONE /23, verified on the UniFi controller 2026-10-27. The lower half holds this file's static registry; the Proxmox management addresses that were there are on `Infra` since C2 and C3 (nodes `192.168.2.2`–`.4`, UI `https://192.168.2.2:8006`). The upper half holds the QNAP (`ai-storage` = `192.168.1.225`), the UniFi Cloud Key (`192.168.1.152`) and DHCP clients. Same L2 segment, not routed |
| `192.168.2.0/24`, `.20`, `.25`, `.30`, `.40`, `.50`, `.60`, `.99` | UniFi VLANs Infra (VLAN 2; the edge VIP is `192.168.2.51` there and the edge Apps VIP `192.168.2.53`, reserved for them: no guest and no DHCP range may take either; C2 moved the cluster's control planes into it (2026-12-30), and C2/C3 the cloudlab model-server CTs `192.168.2.26`–`.28` and GPU hosts `192.168.2.20`–`.22` (2026-12-31), `docs/runbooks/infra-zone-move.md`; its statics are in the table "Infra (VLAN 2)" below; it was named Lab until the owner renamed it Infra on 2026-12-29), Smarthome, Automation, Appliances, Cameras, Trusted, Guest, Mgmt | Routed through the UXG. Trusted (`.50`) and Mgmt (`.99`) are trusted sources for the edge's private hosts (`docs/standards/edge-ingress.md`) |
| `192.168.3.0/24` | UniFi network `Lab` (VLAN 3, gateway and DNS `192.168.3.1`, the UXG; a zone of its own): the untrusted guests, which run agent- and PR-written code | New for C1 (owner decision 2026-12-29). Every guest on it is static, with the host number it had on `Home` (`192.168.0.N` → `192.168.3.N`); DHCP only `.240`–`.250`. ailab allocates its statics in the table "Lab (VLAN 3)" below. In the edge's LAN tier, never its admin tier (`kubernetes/edge/hostnames.yaml`) |

The eight VLANs of the second row (`192.168.2.0/24`, `.20`, `.25`, `.30`, `.40`, `.50`, `.60` and `.99`, each a `/24`;
the UniFi controller's network list, 2026-12-25) all lie outside ailab's `/23`. The home network owns them (the
`cchifor/home` repo): ailab tooling must not allocate addresses in them. `Infra` (VLAN 2) and `Lab` (VLAN 3) are the
exceptions: the home network owns each network, its zone and its rules, and ailab and cloudlab allocate their machines'
statics in it, in its table below.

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

> ⚠️ **These networks are SHARED with the `cloudlab` GPU cluster** (separate Proxmox cluster, separate repo
> `../cloudlab`). Its hosts and LXCs hold `.20`–`.22` and `.26`–`.28` on `Infra` (since 2026-12-31; the same host
> numbers on `Home` before), its CI runner VMs are on `Lab`, and its Windows VM holds `.38` here. An ailab-only scan
> can report such an address as free. It is NOT. Check both repos before allocating.

> **Released 2026-12-31.** Every Home address whose machine moved to `Lab` (C1) or `Infra` (C2, C3) is released, except
> `.40` (see its row): by 13:00Z that day at the latest, when the last transition rule was gone; a row gives an earlier time
> where there is one. The UniFi controller held no fixed IP, no live client and no DNS record on any of them. Their rows
> below say **free** and keep the last holder. Before one is allocated again, search
> both repositories for the address (a variable, a pin or a rule of its last holder may still name it), and repeat the check on the
> controller's client list and by ping and ARP.

| Range / IP | Owner | vmid | Source of truth |
|---|---|---|---|
| `.1` | LAN gateway | — | router |
| `.2 / .3 / .4` | **free** — were the Proxmox hosts `ai-node1/2/3`, on `Infra` as `192.168.2.2` / `.3` / `.4` since 2026-12-30 (C2); released 2026-12-31 | — | — |
| `.5 / .6` | **free** — were 🔒 **cloudlab** CI runner VMs `cloud-ci-7/8` (6107–6108, cloud3), on `Lab` since 2026-12-30 (C1, cloudlab #81); released 2026-12-31 | — | — |
| `.7` | **free** — was 🔒 **cloudlab** CI runner VM `cloud-ci-12` (6112, cloud3), on `Lab` since 2026-12-30 (C1, cloudlab #81); released 2026-12-31 | — | — |
| `.8`–`.11` | **free** — were the dev-worker VMs `dev-worker-1..4`, on `Lab` at the same host number since 2026-12-30 (C1: `.8` and `.10` #2980, `.9` #2982, `.11` #2989; table below); released 2026-12-31 | — | — |
| `.12` | **free** — was 🔒 **cloudlab** CI runner VM `cloud-ci-13` (6113, cloud3), on `Lab` since 2026-12-30 (C1, cloudlab #81), and `dev-worker-5` until the 2026-09-23 re-slot; released 2026-12-31 | — | — |
| `.13` | **free** — was the operator VM `dev-operator` (4210), **on `Infra` as `192.168.2.13` since 2026-12-30** (C2, net0 `tag=2` set by hand, `infra_vlan_guests` in `kubernetes/infra/dev-workers/infra-vlan.tf`); released 2026-12-31. The VM was created here on 2026-12-27 as `operator-1` (renamed 2026-12-28 by owner decision), after the 🔒 **cloudlab** CI runner VM `cloud-ci-9` (6109, retired 2026-12-27) and `dev-worker-6` (retired 2026-09-21) | — | — |
| `.14`–`.18` | **free** — were the CI runner VMs `ci-runner-1..5` (4101–4105), all five on `Lab` at the same host number since 2026-12-30 (C1; table below); released 2026-12-31 | — | — |
| `.19` | **free** — was CI runner VM `ci-runner-6` (4106), on `Lab` since 2026-12-30 (C1, #2962); released 2026-12-31 | — | — |
| `.20 / .21 / .22` | **free** — were the 🔒 **cloudlab** GPU hosts `cloud1/2/3`, on `Infra` as `192.168.2.20` / `.21` / `.22` (`vmbr0v2` over `bond0.2`) since 2026-12-31 (C3: cloud2 12:05Z, cloud3 12:37Z, cloud1 12:53Z; cloudlab #88, their monitoring targets #85); released 2026-12-31 | — | — |
| `.23` | **free** — was CI runner VM `ci-runner-10` (4110, ai-node2), retired by owner decision on 2026-12-27 to make room on ai-node2 for `dev-worker-8` (now `dev-worker-6`). VM 4110 was destroyed on 2026-12-27 at 12:50Z, and its Gitea registration (id 17) was deleted at 12:50Z. At 12:50:17Z nothing answered ping or ARP on `.23`. Checked on the UniFi controller on 2026-12-31: no fixed IP, no client, no DNS record (its old record `ci-runner-10.lan` was deleted that day at 09:08:58Z). Repeat the ping and ARP check before allocating it. Inside `kubernetes/edge/hostnames.yaml` `admin_sources.exclude` (`.0/27`) | — | — |
| `.24 / .25` | **free** — were the reviewer VMs `reviewer-1/2` (4501–4502), on `Lab` at the same host number since 2026-12-30 (C1, table below); released 2026-12-31 | — | — |
| `.26` | **free** — was 🔒 **cloudlab** LXC `cloud-llm-3` (5101, cloud3), on `Infra` as `192.168.2.26` (net0 `tag=2`) since 2026-12-31 (C2; ailab #3009–#3011, cloudlab #83, #84); released 2026-12-31 11:22Z | — | — |
| `.27 / .28` | **free** — were 🔒 **cloudlab** LXCs `cloud-exec-1/2` (5102 cloud1, 5103 cloud2), on `Infra` as `192.168.2.27` / `192.168.2.28` (net0 `tag=2`) since 2026-12-31 (C2; ailab #3009–#3011, cloudlab #83, #84); released 2026-12-31 11:22Z | — | — |
| `.29` | **free** — was 🔒 **cloudlab** CI runner VM `cloud-ci-6` (6106, cloud1), on `Lab` since 2026-12-30 (C1, cloudlab #82), and `ci-runner-7` until 2026-09-16; released 2026-12-31 | — | — |
| `.30` | **free** — was 🔒 **cloudlab** CI runner VM `cloud-ci-5` (6105, cloud3), on `Lab` since 2026-12-30 (C1, cloudlab #81), and `ci-runner-8` until 2026-09-12; released 2026-12-31 | — | — |
| `.31` | **free** — was CI runner VM `ci-runner-9` (4109), on `Lab` since 2026-12-30 (C1, ai-node3's batch, #2962); released 2026-12-31 | — | — |
| `.32 / .33` | **free** — were 🔒 **cloudlab** CI runner VMs `cloud-ci-1/2` (6101–6102, cloud1), on `Lab` since 2026-12-30 (C1, cloudlab #82, #80); released 2026-12-31 | — | — |
| `.34 / .35` | **free** — were 🔒 **cloudlab** CI runner VMs `cloud-ci-3/4` (6103–6104, cloud3), on `Lab` since 2026-12-30 (C1, cloudlab #81); released 2026-12-31 | — | — |
| `.36` | **free** — was the OCI registry LXC `ai-registry` (5005), **on `Infra` as `192.168.2.36` since 2026-12-30** (C2, net0 `tag=2`); released 2026-12-31 | — | — |
| `.37` | **free** — was 🔒 **cloudlab** CI runner VM `cloud-ci-14` (6114, cloud1), on `Lab` since 2026-12-30 (C1, cloudlab #80), and Talos env-node `talos-env-node-1` (4401) until the test-env pool was retired (ADR 0037); released 2026-12-31 | — | — |
| `.38` | 🔒 **cloudlab** Windows 11 Pro VM `constantin-win-01` (renamed from `cloud-win-1` 2026-09-30; cloud3; RDP + key-only SSH; admin credential `af/estate/cloudlab-win11`; allocated 2026-09-30). The guest sets the address itself — no cloud-init — from `guest.json` | 6201 | `../cloudlab/kubernetes/infra/windows-vm/guest.json` |
| `.39` | **free** — was 🔒 **cloudlab** CI runner VM `cloud-ci-15` (6115, cloud1), on `Lab` since 2026-12-30 (C1, cloudlab #80); released 2026-12-31 | — | — |
| `.40` | reserved: the former address of the Talos control-plane VIP (k8s API `:6443`), which is `192.168.2.40` on `Infra` since 2026-12-30 (C2). Nothing answers here, but the service-account issuer and the API audiences keep the string `https://192.168.0.40:6443`, so no other machine takes the address while they name it. This row goes free only with the change that gives the cluster another issuer | — | `kubernetes/infra/machine-config/controlplane.yaml.tftpl` (`service-account-issuer`, `api-audiences`) |
| `.41 / .42 / .43` | **free** — were the Talos control-plane VMs `talos-cp1/2/3` (4001–4003), on `Infra` as `192.168.2.41` / `.42` / `.43` since 2026-12-30 (C2); released 2026-12-31 | — | — |
| `.44` | **free** — was 🔒 **cloudlab** CI runner VM `cloud-ci-10` (6110, cloud2), on `Lab` since 2026-12-30 (C1, cloudlab #79), and AI LLM LXC `ai-llm-1` (5001) until 2026-10-02; released 2026-12-31 | — | — |
| `.45 / .46` | **free** — were the dev-worker VMs `dev-worker-5` / `dev-worker-6` (4207 / 4208; created 2026-12-27 as `dev-worker-7` / `dev-worker-8`, renamed 2026-12-28), on `Lab` at the same host number since 2026-12-30 (C1, #2968, #2993), and before that the AI LLM LXCs `ai-llm-2/3` (5002–5003, ADR 0044; the owner ended their rollback window on 2026-12-27); released 2026-12-31 | — | — |
| `.47 / .48 / .49` | **free** — were the Talos agent-node VMs `agent-node-1/2/3` (4301–4303, ADR 0019), on `Infra` as `192.168.2.47` / `.48` / `.49` since 2026-12-30 (C2); released 2026-12-31 | — | — |
| `.50` | **free** — was 🔒 **cloudlab** CI runner VM `cloud-ci-11` (6111, cloud2), on `Lab` since 2026-12-30 (C1, cloudlab #79); released 2026-12-31 | — | — |
| `.51` | reserved: the edge's former address, reserved 2026-10-27 for MetalLB pool `edge` (ADR 0040). The **edge ingress VIP** is `192.168.2.51` on `Infra`, the same host number (C2; pool `edge-infra`; `docs/runbooks/edge-ingress.md`, "Where things are"). This row goes free only with the change that removes pool `edge` | — | `kubernetes/apps/infrastructure/metallb-config/`, `kubernetes/edge/hostnames.yaml` |
| `.52` | Talos relay-worker node `relay-worker-1` (ai-node3; the dedicated Relay worker pool, #1676). Provisioned 2026-11-08 after the DHCP pool start moved to `.53`. Its pod and VM egress is SNATed to this address, so it is in `kubernetes/edge/hostnames.yaml` `trusted_sources.exclude` like every Talos node | 4304 | `kubernetes/infra/agent-nodes/relay-workers.tf` (opt-in, gitignored `relay-workers.tfvars`) |
| `.53` | reserved: the host number of the **edge Apps VIP**, which is `192.168.2.53` on `Infra` (owner decision 2027-01-01; the same-host-number rule). It was verified free here on 2026-12-25 (the UniFi controller's client list, a ping and an ARP check; the home device `mxchip` that held its lease had moved into the pool) and re-checked 2026-12-27. It stays in `kubernetes/edge/hostnames.yaml` `admin_sources.exclude` (added by #2701), so the edge never treats it as an admin source. A Kubernetes node allocated here also goes into `trusted_sources.exclude` (the rule below the table). | — | — |
| `.54 / .55 / .56` | **free**, static and outside the DHCP pool (which starts at `.57`) — were 🔒 **cloudlab** CI runner VMs `cloud-ci-16/17/18` (6116–6118, cloud2), on `Lab`: `.56` since 2026-12-29 (cloudlab #78), `.54` and `.55` since 2026-12-30 (cloudlab #79); released 2026-12-31. They stay in `kubernetes/edge/hostnames.yaml` `admin_sources.exclude`, like the rest of the block | — | — |
| `.57`–`.1.254` | router DHCP pool (see the warning above: it also holds unreserved non-lab devices) | — | UniFi controller (`kubernetes/edge/gateway.yaml` from P3) |

**Free static space: the rows marked free above**, since 2026-12-31 nearly the whole block. A new machine rarely
belongs here: a guest that runs agent- or PR-written code goes to `Lab`, infrastructure to `Infra` (their tables are
below). Before C1, C2 and C3 the block was short of addresses: `.53` was verified free on 2026-12-25 and `.23` has been free
since VM 4110's destroy on 2026-12-27 (see their rows), and before that there was none from 2026-10-12 (`.45`/`.46`, released 2026-12-08 by ADR 0044, stayed reserved until the owner ended its rollback window on 2026-12-27, the day they went to `dev-worker-7`/`8`), when `.37`/`.39` went to the cloud1 CI runners
`cloud-ci-14`/`15` (they had been released 2026-10-10 with the test-env pool, ADR 0037). Before
that there was none since 2026-10-04, when the last five — `.7`, `.12`, `.13`, `.44`, `.50` — went to the
cloudlab CI runner VMs `cloud-ci-9..13`; `.29`, `.30` and `.32`–`.35` went to cloud runners on
2026-09-23, `.5`/`.6` on 2026-09-30, and `.38` to the cloudlab Windows VM `constantin-win-01` on
2026-09-30. `.52` came from a pool shrink on 2026-11-08 (`relay-worker-1`), and `.53`–`.56` from another on
2026-12-21 (`.54`–`.56` reserved for cloud2 CI runners, allocated to `cloud-ci-16/17/18` on 2026-12-26; `.53` stayed held by a home device's lease until it was
verified free on 2026-12-25, and is reserved since 2027-01-01 as the host number of the edge Apps VIP on `Infra`). After the free rows, the next static address needs either a release (a retired guest's row going back to free) or another deliberate shrink of the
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
decisions. All guests of C1 are on `Lab`, the last of them since 2026-12-30; a `reserved` row names a machine that is on
`Home` or `Infra` and keeps its host number unused here. Allocate from the `free` rows ONLY, and update this table in the
SAME change that allocates the address.

Rules:

- **Same host number.** A guest that moves from `Home` keeps its host number: `192.168.0.N` → `192.168.3.N`. So a
  host number that belongs to a machine on `Home` or on `Infra` stays **unused** here (`reserved`). C2 and C3 took the
  infrastructure among them to `192.168.2.N` on `Infra` (the table below this one).
- **A Home row keeps its address until the move is verified.** While a guest moves it holds both rows, until its
  per-guest check passes (`docs/runbooks/dev-workers.md`, "VLAN move (C1)"); then its Home row goes back to free. The
  undo is the guest's old NIC tag, `ipconfig0` and netplan, which needs the Home address still free. For the guests of
  C1 that ended on 2026-12-31: their Home addresses are released.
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
| `.2 / .3 / .4` | reserved: the Proxmox hosts `ai-node1/2/3` are on `Infra` (`192.168.2.2`–`.4`) since 2026-12-30 (C2), not on `Lab` | — | — |
| `.5 / .6 / .7` | 🔒 **cloudlab** `cloud-ci-7/8/12` (cloud3) — on `Lab` since 2026-12-30 (C1, cloud3's batch, cloudlab #81) | 6107, 6108, 6112 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.8`–`.11` | Dev-worker VMs `dev-worker-1..4` — slot ≠ vmid since the 2026-09-23 re-slot: `.10` = `dev-worker-3` = vmid 4204, `.11` = `dev-worker-4` = vmid 4205; `dev-worker-1` (`.8`) and `dev-worker-3` (`.10`) on `Lab` since 2026-12-30 (#2980), `dev-worker-2` (`.9`) since 2026-12-30 (#2982), `dev-worker-4` (`.11`) since 2026-12-30 (#2989) | 4201, 4202, 4204, 4205 | `kubernetes/infra/dev-workers/variables.tf` |
| `.12` | 🔒 **cloudlab** `cloud-ci-13` (cloud3) — on `Lab` since 2026-12-30 (C1, cloudlab #81) | 6113 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.13` | reserved: `dev-operator` is never on `Lab` (decision 2026-12-29); it is on `Infra` as `192.168.2.13` since C2 | — | — |
| `.14`–`.18` | CI runner VMs `ci-runner-1..5` — all five on `Lab` since 2026-12-30 (C1); `ci-runner-2` (`.15`, 4102), the ailab canary, is on `Lab` since 2026-12-30 (#2941), and `ci-runner-4` (`.17`, 4104) and `ci-runner-5` (`.18`, 4105) since 2026-12-30 too, in one batch (#2949), `ci-runner-1` (`.14`, 4101) after the pin's removal (#2953, #2965), and `ci-runner-3` (`.16`, 4103) with ai-node3's batch (#2962). The canary is not `ci-runner-1`: `.14` was the dsh validator pin (its role asserted `192.168.0.14`), so `ci-runner-1` moved together with the pin's removal (`docs/runbooks/dev-workers.md`, "VLAN move (C1)") | 4101–4105 | `kubernetes/infra/runners/variables.tf` |
| `.19` | CI runner VM `ci-runner-6` — on `Lab` since 2026-12-30 (C1, ai-node3's batch, #2962) | 4106 | `kubernetes/infra/runners/variables.tf` |
| `.20 / .21 / .22` | reserved: 🔒 **cloudlab** GPU hosts `cloud1/2/3` — on `Infra` (`192.168.2.20`–`.22`) since 2026-12-31 (C3), not on `Lab`; the host numbers stay theirs | — | — |
| `.23` | **free** (free on `Home` too) | — | — |
| `.24 / .25` | Reviewer VMs `reviewer-1/2` — on `Lab` since 2026-12-30 (C1: `reviewer-2` 21:43Z, `reviewer-1` 21:45Z; net0 `tag=3` set by hand, as they are in no tofu state, see "VMs not managed by OpenTofu") | 4501–4502 | ⚠️ unmanaged; `kubernetes/infra/reviewers/variables.tf` declares them, `lab-vlan.tf` lists both |
| `.26 / .27 / .28` | reserved: 🔒 **cloudlab** LXCs `cloud-llm-3`, `cloud-exec-1/2` are on `Infra` (`192.168.2.26`–`.28`) since 2026-12-31 (C2), not on `Lab` (model servers: infrastructure) | — | — |
| `.29 / .30` | 🔒 **cloudlab** `cloud-ci-6/5` (cloud1 / cloud3) — on `Lab` since 2026-12-30 (C1: `.30` cloudlab #81, `.29` cloudlab #82) | 6106, 6105 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.31` | CI runner VM `ci-runner-9` — on `Lab` since 2026-12-30 (C1, ai-node3's batch, #2962) | 4109 | `kubernetes/infra/runners/variables.tf` |
| `.32`–`.35` | 🔒 **cloudlab** `cloud-ci-1/2/3/4` — on `Lab` since 2026-12-30 (C1: `.32` cloudlab #82 and `.33` cloudlab #80, cloud1; `.34 / .35` cloudlab #81, cloud3) | 6101–6104 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.36` | reserved: the OCI registry LXC `ai-registry` is on `Infra` (`192.168.2.36`) since 2026-12-30 (C2), not on `Lab` | — | — |
| `.37` | 🔒 **cloudlab** `cloud-ci-14` (cloud1) — on `Lab` since 2026-12-30 (C1, cloud1's first step, cloudlab #80) | 6114 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.38` | reserved: `constantin-win-01` stays on `Home` (decision 2026-12-29) | — | — |
| `.39` | 🔒 **cloudlab** `cloud-ci-15` (cloud1) — on `Lab` since 2026-12-30 (C1, cloudlab #80) | 6115 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.40`–`.43` | reserved: the Talos VIP and control planes are on `Infra` (`192.168.2.40`–`.43`) since 2026-12-30 (C2), not on `Lab` | — | — |
| `.44` | 🔒 **cloudlab** `cloud-ci-10` (cloud2) — on `Lab` since 2026-12-30 (C1, cloud2's batch, cloudlab #79) | 6110 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.45 / .46` | Dev-worker VMs `dev-worker-5` / `dev-worker-6` — `dev-worker-5` on `Lab` since 2026-12-30 (#2968, the dev-worker canary), `dev-worker-6` since 2026-12-30 (#2993) | 4207 / 4208 | `kubernetes/infra/dev-workers/variables.tf` |
| `.47 / .48 / .49` | reserved: the Talos agent nodes are on `Infra` (`192.168.2.47`–`.49`) since 2026-12-30 (C2), not on `Lab` | — | — |
| `.50` | 🔒 **cloudlab** `cloud-ci-11` (cloud2) — on `Lab` since 2026-12-30 (C1, cloudlab #79) | 6111 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.51` | reserved: the edge VIP's host number, which is `192.168.2.51` on `Infra` | — | — |
| `.52` | reserved: `relay-worker-1` stays on `Home` (decision 2026-12-29) | — | — |
| `.53` | reserved: the edge Apps VIP's host number, which is `192.168.2.53` on `Infra` | — | — |
| `.54 / .55 / .56` | 🔒 **cloudlab** `cloud-ci-16/17/18` (cloud2) — on `Lab`: `.56` since 2026-12-29 (its first boot, cloudlab #78), `.54` and `.55` since 2026-12-30 (cloudlab #79) | 6116–6118 | `../cloudlab/kubernetes/infra/ci-runners/variables.tf` |
| `.57`–`.199` | **free**, except `.141`–`.143` and `.190`: reserved for the `home-lab` claude workers if they move (the `homelab` repo; owner open) | — | — |
| `.200`–`.239` | **free** statics | — | — |
| `.240`–`.250` | Lab DHCP pool, for a test VM and for recovery. No moved guest uses it | — | UniFi controller (`cchifor/home`) |

### Infra (VLAN 2) `192.168.2.0/24` — static allocations (IPAM registry)

**This table is the IPAM registry for `Infra`.** Written 2026-12-31, after C2 and C3
(`docs/runbooks/infra-zone-move.md`), with the addresses that the moves gave. Update this table in the SAME change that
allocates an address.

**Infra: no DHCP; static addresses only; the stored range .101-.254 is unused.**

Rules:

- **Same host number.** A machine that moved from `Home` kept its host number: `192.168.0.N` → `192.168.2.N`. So a host
  number that belongs to a machine on `Home` or on `Lab` stays **unused** here (`reserved`).
- **Infrastructure only**: Proxmox hosts, Talos nodes, the registry, model servers and the operator VM. A guest that runs
  agent- or PR-written code goes to `Lab`.
- Prefix `/24`, gateway `192.168.2.1`: never the `/23` of `Home`.
- **At the edge** (`kubernetes/edge/hostnames.yaml`) the whole network is in `admin_sources.exclude`, and only
  `192.168.2.13/32` is in the LAN tier. The address of a Kubernetes node or a Proxmox host allocated here also goes into
  `trusted_sources.exclude`, in the same change.

| Range / IP | Owner | vmid | Source of truth |
|---|---|---|---|
| `.1` | Infra gateway and DNS (the UXG). Its local DNS records are site-wide, as on `Lab` | — | UniFi controller (`cchifor/home`) |
| `.2 / .3 / .4` | Proxmox hosts `ai-node1/2/3` — since 2026-12-30 (C2) | — | `inventory/hosts.yml` |
| `.5`–`.12` | reserved: the host numbers of guests on `Lab` | — | — |
| `.13` | Operator VM `dev-operator` (ai-node2; the VM the operator session runs on instead of the owner's workstation) — since 2026-12-30 (C2; net0 `tag=2`). Not a Kubernetes node. In the edge's LAN tier; admitting it to the admin tier is a separate owner decision | 4210 | `kubernetes/infra/dev-workers/variables.tf`, `infra-vlan.tf` |
| `.14`–`.19` | reserved: the host numbers of guests on `Lab` | — | — |
| `.20 / .21 / .22` | 🔒 **cloudlab** GPU hosts `cloud1/2/3` (bare metal, static; `vmbr0v2` over `bond0.2`) — since 2026-12-31 (C3; cloudlab #88) | — | `../cloudlab/inventory/hosts.yml` |
| `.23` | not allocated (free on `Home` and `Lab` too) | — | — |
| `.24 / .25` | reserved: the host numbers of guests on `Lab` | — | — |
| `.26` | 🔒 **cloudlab** LXC `cloud-llm-3` (cloud3; model server) — since 2026-12-31 (C2; net0 `tag=2`) | 5101 | `../cloudlab/README.md` |
| `.27 / .28` | 🔒 **cloudlab** LXCs `cloud-exec-1/2` (cloud1 / cloud2; model servers) — since 2026-12-31 (C2; net0 `tag=2`) | 5102–5103 | `../cloudlab/kubernetes/infra/executor-lxc/variables.tf` |
| `.29`–`.35` | reserved: the host numbers of guests on `Lab` | — | — |
| `.36` | OCI registry LXC `ai-registry` (ai-node3) — since 2026-12-30 (C2; net0 `tag=2`) | 5005 | `kubernetes/infra/registry-lxc/variables.tf` (`registry_lxc_n3`) |
| `.37` | reserved: the host number of a guest on `Lab` | — | — |
| `.38` | reserved: `constantin-win-01` stays on `Home` (decision 2026-12-29) | — | — |
| `.39` | reserved: the host number of a guest on `Lab` | — | — |
| `.40` | Talos control-plane VIP (k8s API `:6443`) — since 2026-12-30 (C2) | — | `kubernetes/infra/variables.tf`, `kubernetes/infra/agent-nodes/variables.tf` (`cluster_vip`) |
| `.41 / .42 / .43` | Talos control-plane VMs `talos-cp1/2/3` — since 2026-12-30 (C2: cp2 15:14Z, cp3 18:57Z, cp1 21:17Z) | 4001–4003 | `kubernetes/infra/variables.tf` |
| `.44`–`.46` | reserved: the host numbers of guests on `Lab` | — | — |
| `.47 / .48 / .49` | Talos agent-node VMs `agent-node-1/2/3` (ADR 0019) — since 2026-12-30 (C2: agent-node-2 15:10Z, agent-node-3 18:53Z, agent-node-1 21:13Z) | 4301–4303 | `kubernetes/infra/agent-nodes/variables.tf` |
| `.50` | reserved: the host number of a guest on `Lab` | — | — |
| `.51` | **Edge ingress VIP** (MetalLB pool `edge-infra`; ADR 0040, `docs/runbooks/edge-ingress.md`, "Where things are") | — | `kubernetes/apps/infrastructure/metallb-config/`, `kubernetes/edge/hostnames.yaml` |
| `.52` | reserved: `relay-worker-1` stays on `Home` | — | — |
| `.53` | **Edge Apps VIP** (MetalLB pool `edge-infra`, Service `edge-proxy-apps`: the Workbricks Apps, `*.c1.sandbox.chifor.me`, on the `edge-proxy` apps listener `:8444`; ADR 0040, amendment 2026-12-26; owner decision 2027-01-01). LAN ONLY: no WAN forward targets it, and `gateway.py` stops every plan while one does. A static outside the stored DHCP range; `.53` is reserved on `Home` and `Lab` | — | `kubernetes/apps/infrastructure/metallb-config/`, `kubernetes/apps/apps/edge/proxy/services.yaml`, `kubernetes/edge/hostnames.yaml` (`apps_vip`) |
| `.54`–`.56` | reserved: the host numbers of guests on `Lab` | — | — |
| `.57`–`.100` | not allocated | — | — |
| `.101`–`.254` | not allocated, and no static goes here while the controller stores this range as the network's DHCP range. DHCP is off, so the range is unused; a static in it would collide as soon as somebody turned DHCP on | — | UniFi controller (`cchifor/home`) |

Before the first use of an address marked "not allocated", check it on the UniFi controller's client list and by ping and
ARP: this table records what the two repositories allocated.

### WAN port forwards (UniFi UXG)

The two Nextcloud forwards were verified on the controller 2026-10-27, the 443 forward with its present target
2026-12-30. The 443 forward is the edge reconciler's (`just edge-gateway-plan`, ADR 0040; its ID is recorded in
`kubernetes/edge/gateway-state.yaml`). The reconciler never touches the other two, which are not ailab's.

| WAN port | Target | Owner |
|---|---|---|
| 443/tcp | `192.168.2.51:443` (edge VIP) | ailab edge, `ailab-edge-https` |
| *(none)* | never `192.168.2.53` (the edge Apps VIP is LAN only; `gateway.py` stops every plan while a forward targets it) | — |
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

**`10.66.1.0/24` is ALLOCATED to `ai-node3` (2026-12-25) and applied there since 2026-12-29; `10.66.2.0/24` and
`10.66.3.0/24` are RESERVED and not applied.** One Proxmox SDN Simple zone, one VNet and one `/24` per Proxmox host, for the Relay agent VMs
(relay #1051; `docs/runbooks/relay-agent-sdn.md`). Only `ai-node3` gets its VNet in the first version (owner
decision D21); the other two are reserved now because the hosts' outer firewall table is one file that names all
three. The number in a zone's or VNet's name is the host's; the third octet of the `/24` is not.
Each `/24` exists only on its host: the host is the gateway, serves DHCP and DNS on
the gateway address (its own service with dnsmasq, on the VNet interface only, never on `vmbr0`; every VMID has
one fixed address of the range) and rewrites agent traffic
to its own LAN address on the way out (SNAT). These networks never appear on the LAN, take no LAN
address and need no change on the UXG or a switch. Agents on a host reach the edge as that host's
address on `Infra` (`192.168.2.2`, `.3` or `.4`, since C2).

The machine-readable copy is `kubernetes/infra/relay-agent-sdn/vnets.yaml`, and every reader takes the
values from there. Change both in one pull request; `scripts/tests/test_relay_agent_network.py` fails if
a row here disagrees with that file, or if that file marks a host `apply` whose row here is not `ALLOCATED`.

| Network | Purpose | Zone / VNet (bridge on the host) | Gateway | DHCP range | State |
|---|---|---|---|---|---|
| `10.66.1.0/24` | Relay agent VNet on `ai-node3` | `agentz3` / `agentv3` | `10.66.1.1` | `10.66.1.100`–`10.66.1.220` | ALLOCATED 2026-12-25 for R0, applied 2026-12-29 |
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
| `ai-node1` | 192.168.2.2 | Thunderbolt → QNAP | `thunderbolt0` | USB4 router `pci-0000:c7:00.6` |
| `ai-node2` | 192.168.2.3 | Thunderbolt → QNAP | `thunderbolt0` | USB4 router `pci-0000:c7:00.6` |
| `ai-node3` | 192.168.2.4 | Thunderbolt→10GbE → QNAP eth1 (direct) | `enp99s0` | AQC113 (`atlantic`); TB boot params req'd |

The QNAP enumerates over Thunderbolt on both TB nodes (`thunderbolt 1-2: … Intel Corp. ai-storage`)
and a `thunderbolt-net` netdev already exists — so Linux↔QNAP T2E is viable; we just assign IPs.

## Firewall / routing notes

- No routing needed *between* the storage /30s (hub-spoke; each node only talks to the QNAP).
- Keep NFS/iSCSI bound to the storage interfaces on the QNAP where possible.
- Management (SSH/API) of the Proxmox hosts is on `Infra` `192.168.2.x`: ai-node1–3 since 2026-12-30 (C2), cloud1–3 since
  2026-12-31 (C3).
  The QNAP (`192.168.1.225`) and the UniFi Cloud Key (`192.168.1.152`) are still managed on `Home`.
- Wake-on-LAN for `cloud1/2/3`: cloud-power's sender (`cloud-power-wol`) is hostNetwork on a Talos node, so it sends from
  `Infra`. Before ailab #3035 it broadcasts to `255.255.255.255` and to Home's `192.168.0.255` / `192.168.1.255`, which are
  not on-link from `Infra`; #3035 adds `192.168.2.255`. The fallback is cloudlab `scripts/wol.py` from `Home`
  (`192.168.0.255`, `192.168.1.255`, `255.255.255.255`). The hosts have run without a break since before they moved, so
  neither path has been tried since; the one from `Infra` is untested until the first wake after #3035.
