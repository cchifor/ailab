# Runbook: the host outer filter of the Relay agent VNets

Status: **DRAFT, nothing applied.** No command on this page has been run against the estate. The
renderer, the rule checks, the host tool and the role's shape are tested offline
(`scripts/tests/test_relay_agent_outer_filter.py`). The rendered file was loaded once in a throwaway VM
(Debian's kernel 6.12, `nftables` 1.1.3), **never on a kernel of a host**. The role proves the file on the host, in a scratch
network namespace, before anything is loaded. [Not proved](#not-proved) lists every other point.

This is stage S20e of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A5 "Outer layer" and section D). Agent VMs sit
on one Proxmox SDN VNet per host (S20b). The inner filter layer is the Proxmox firewall: the NIC
flag, the VM firewall and the `relay-agent-egress` group (S21b, S21c). All of it is one mechanism,
and with `pve-firewall` stopped or one enable switch off, an agent VM would reach its host on 8006
and 22 and be forwarded to the LAN. This stage adds a second mechanism that `pve-firewall` does not
own: three static nftables tables on each host, in one file.

**Nothing on this page is done by hand.** The table is staged, loaded and enabled on each host by
the host itself: the host tier's pull wrapper runs `ansible/relay-agent-host.yml` with a local
connection from a signed release tag. The wrapper arms the role's dead-man timer before a load
and cancels it only after its health check is green (`docs/runbooks/relay-agent-host-pull.md`,
"The network-change protocol"). The
order, the human acts and the secret names are in
[relay-agent-automation.md](relay-agent-automation.md). The adopted executor design answers owner
act **OA1** for this role: Ansible runs on the host, never from a workstation.

## What the tables do

The first table, `inet relay_agent_outer`, is the filter. The second, `bridge relay_agent_ports`, is
[below](#which-address-a-vm-may-use), and so is the third, `arp relay_agent_arp` ([frames to the host itself](#frames-to-the-host-itself)).
One file loads and replaces all three at once, the same on the three hosts. Where this page says "the table" and means none by
name, it means all of them: they are loaded, checked and removed together, and one that is missing means "not loaded".

The filter judges a packet only if
the packet enters or leaves an agent VNet bridge, or if the host's IP stack receives it on the
firewall bridge (the set `@agent_fwbr`, below) or on the tap device (`@agent_tap`) of an **agent** VM. Both base chains are
`policy accept`. Each holds two fixed rules for those devices and then nothing but a jump
guarded by the agent VNet names, so corosync, NFS, the control planes and their storage path through
`ai-node3`, every other guest and the LAN never reach one of its rules. A CI test fails if that
changes.

**Before and after, per host**, is a rendered page:
[`files/generated/rule-sets.md`](../../ansible/roles/relay_agent_outer_filter/files/generated/rule-sets.md).
CI renders it with the table and refuses a stale one, so it is in the pull request's diff. The
"before" of the repository is the role `storage_router` with the inventory's values. The "before" of
the host itself is not in the repository: the owner bootstrap records it once, before its first
change ([relay-agent-bootstrap.md](relay-agent-bootstrap.md)).

| Packet | Decision |
| --- | --- |
| Received by the host on an agent VM's firewall bridge (`iifname @agent_fwbr`, input hook), anything | Drop |
| Received by the host on an agent VM's own tap device (`iifname @agent_tap`, input hook), anything; ARP too, by the third table | Drop |
| Routed by the host from an agent VM's firewall bridge to any other interface (forward hook) | Drop |
| Bridged across a firewall bridge (in and out on the same `fwbr`) | Not judged here |
| Anything on the firewall bridge of another guest (a Talos control plane, a runner) | Not judged here |
| From an agent VNet, forwarded, IPv6 | Drop |
| From an agent VNet to the LAN registry `192.168.2.36`, any port, any protocol, any source | Drop, by a rule of its own before every other IPv4 rule: its own counter, its own log prefix |
| From an agent VNet, forwarded, leaving by anything but `vmbr0v2` | Drop (`vmbr0`, the storage links, another VNet, a sibling on the same VNet) |
| From an agent VNet, forwarded, source outside that VNet's `/24` | Drop |
| From an agent VNet to `192.168.2.51` tcp/443 (the edge pin, from the pin table) | Accept |
| From an agent VNet to the hard-deny set of plan A5 | Drop |
| From an agent VNet to the internet on 25, 465, 587, 53 or 853, tcp or udp | Drop, each by a rule and a counter of its own. The ports are `EXCEPT_PORTS` and `DNS_PORT` of `scripts/relay_agent_firewall.py`, the one source that the NIC group and `exceptPorts` of relay's site input use too |
| From an agent VNet to anything else (the internet) | Passes this table; the NIC group (S21b) is what narrows it |
| An answer into an agent VNet, of the edge on 443 | Accept |
| Any other answer into an agent VNet whose question went to the hard-deny set, or to a closed port | Drop, by two rules with counters of their own. The question was dropped, so there is no such answer; one that is counted means that somebody answered what this table did not stop |
| Into an agent VNet, to an address of that VNet's `/24`, established or related | Accept |
| Into an agent VNet, anything else, and all IPv6 | Drop |
| To the host from an agent VNet, udp source port 68 to port 67, any address | Accept (DHCP; a discover is `0.0.0.0` to `255.255.255.255`) |
| To the host from an agent VNet, udp or tcp 53, from the VNet's `/24` to its gateway | Accept (dnsmasq) |
| To the host from an agent VNet, anything else, and all IPv6 | Drop (8006, 22, the host's LAN address, everything) |

The closed ports are those of mail servers, and those of DNS servers other than the VNet's own.

The limits of these rules are recorded with the owner and the operator.

Logging, to the kernel log and so to the journal:

- `relay-agent-outer new: ` for each new connection that passes, with the source **before** SNAT,
  the destination and the port. At most 20 a second, burst 100, for the whole table;
- `relay-agent-outer drop: ` for each drop but the next one. At most 5 a second, burst 20, for the whole
  table;
- `relay-agent-outer registry: ` for each packet dropped on its way to the LAN registry. A limit of its
  own (5 a second, burst 20), so that other drops cannot hide it;
- `relay-agent-outer port: ` for each frame that the second table drops where it enters the host, at a VM's own tap device. A
  limit of its own too. What the filter drops because the host itself received it on that device is a `drop:` line with
  `IN=tap<vmid>i<n>`.

Every rule that drops also has a counter, which is not rate-limited. Two of them have only that and write no line: the third
table's, and the ARP rule of the second table for the firewall bridges.

### The LAN registry

No guest of an agent VNet may reach the registry (`192.168.2.36`): what an agent VM runs comes out of its
image and through the edge, and the images on the registry are not an agent's to read. The hard-deny set
holds its address already. The rule for it alone is there so that **an attempt is visible**:

```
chain forward_from_agent { meta nfproto ipv6 ...  ip daddr 192.168.2.36 counter goto drop_registry  ... }
chain drop_registry      { limit rate 5/second burst 20 packets log prefix "relay-agent-outer registry: " level info
                           counter drop }
```

The renderer takes the address from `relay_agent_lan_address` in the group `registry` of `inventory/hosts.yml`, as it does for the
hosts. A registry that moves gets its new `ansible_host` first, and the table is the same. The key follows with the host release
that brings the new table. Until then this counter stays at the old address, and the hard-deny set holds both. `verify` refuses a table in which that rule is not the first after the IPv6 drop, and one with any accept that
covers the address; the pin table refuses the address as a pin (`scripts/edge/agent_pins.py`). A frame a guest
addresses to its own firewall bridge meets the firewall-bridge guard first and counts there.

### The two chains that change a packet

`snat_from_agent` (`type nat hook postrouting`) rewrites what an agent `/24` sends out of `vmbr0v2` to that
host's LAN address. `ct_zone_agent` (`type filter hook prerouting`, before conntrack) tracks packets on
the firewall bridge of an **agent** VM in zone 1, so that their bridged pass does not settle the
translation of the routed one. Proxmox's SDN would write both itself, the second for every guest of the
host (`-i fwbr+`), so its `snat` is off in `kubernetes/infra/relay-agent-sdn`. A host whose table is gone
has no translation either: its agents get no answer from the LAN, and nothing else changes.

That address is `relay_agent_lan_address` of the host in `inventory/hosts.yml`, and not `ansible_host`. The hosts compare the
table by its hash, so an address in it changes only in the pull request whose host release brings the new table to the hosts.
A host that gets another address before that keeps the old one here: its agents get no answer from outside until the release.
Nothing is opened by it. So a host whose two addresses differ in the inventory waits for a host release. The bridge with
that address, `vmbr0v2`, is in the table too (`UPLINK` in `scripts/relay_agent_outer_filter.py`): when an address goes to another
bridge of the host, the same release changes both. `vmbr0`, the bridge of the other guests on the same card, is in no rule, and is no
way out for an agent VNet.

### The agents' share of the connection table

A host has one connection table for all its guests. When it is full, nobody gets a new connection: not
the control plane's storage, not ssh, not the Proxmox API. A VM that opens connections as fast as it can
would fill it, so `ct state new ct count over 4096` drops what an agent VNet opens beyond that number: to
the internet or the edge, and again to the VNet's own DNS. A third rule (8192) counts on the firewall
bridges, where a packet is tracked before any other rule sees it when `bridge-nf-call-iptables` is on.
Existing connections go on; the drop is counted and logged like any other. So the agents hold at most
16384 entries of a host. The kernel's default is 262144; what the hosts have is read before the first
load (below), and nothing here changes it.

The number is for the VNet and not for one VM, because the first version runs one VM at a time. With more
than one, a VM can use up what its siblings share; it cannot reach the host's other guests.

A packet that conntrack calls invalid is dropped too: it would not be translated, and would leave the host
with an address of the VNet.

### Which address a VM may use

A guest is root in its VM. It can give itself any address, and answer ARP for any. The filter's own rule (a source
outside the VNet's `/24` is dropped) still lets it use a sibling's. So `bridge relay_agent_ports` judges each frame where it
enters the host, at the VM's own tap device and before a bridge has learnt anything from it:

| Frame from `tap<vmid>i0` of an agent, build or template VM | Decision |
| --- | --- |
| IPv4 from the address of that VMID (`10.66.1.100` for `9100`, and so on: [relay-agent-vnet-dns.md](relay-agent-vnet-dns.md), "The address of a VM") | Passes, on to the filter |
| A DHCP question from `0.0.0.0` | Passes |
| ARP that names that same address as its own, or a probe that names none | Passes |
| Anything else: another address, IPv6, a VLAN tag, another protocol | Drop, with a counter and the log prefix `relay-agent-outer port: ` |
| Any frame of a second card (`tap<vmid>i1`) | Drop |

No other guest's tap is in its set, and it judges nothing the host itself sends. The IP address is this table's; the MAC
address is the inner layer's (`macfilter` of the VM's own firewall).

### The firewall bridges

A guest NIC with `firewall=1` is not plugged into the VNet bridge. Proxmox gives it a bridge of its
own, `fwbr<vmid>i<n>`, and joins that to the VNet with a veth pair. The inner layer requires the
flag on every agent NIC, so every agent VM is behind one. That bridge is a network device of the
host. A root user in the guest can address a frame to the bridge's own MAC. The packet then reaches the host's IP stack with `IN=fwbr...`, not
the VNet, and no rule guarded by a VNet name sees it. With `pve-firewall` stopped it would reach
8006 and 22 on the host and, wherever the host forwards, be routed to the LAN and SNATed. That is
the case this table exists for.

So the first rule of each base chain is not guarded by a VNet name:

```
chain input   { ... iifname @agent_fwbr counter goto drop_logged ; iifname @agent_tap counter goto drop_logged ... }
chain forward { ... iifname @agent_fwbr oifname != @agent_fwbr counter goto drop_logged ... }
```

`@agent_fwbr` holds `fwbr<vmid>i*` for each VMID of the agent band, the build band and the template
(`kubernetes/infra/relay-agent-identity/identity.yaml`), and no other name. Another guest's firewall
bridge is not in it, so the table changes nothing for a Talos guest, not even the drop of a stray
broadcast. A test holds that no VMID of 4000 to 6999, where every other guest of the estate is, can be
in the set.

For an agent VM the two rules are expected to touch no legitimate traffic, for two reasons, **both
inferred from Linux bridge behaviour and neither tested on a host**:

- a firewall bridge carries no host address. What a guest sends to the host, or through it, leaves
  the firewall bridge by the veth pair and arrives on the VNet bridge or on another bridge of the host;
- a frame that is only bridged across a firewall bridge passes the forward hook (with
  `bridge-nf-call-iptables` on) with the same bridge as incoming and outgoing interface, which the
  forward rule excludes.

One thing they are expected to count: broadcasts. A broadcast frame from an agent VM with the flag is
also handed to the host's IP stack on its `fwbr`, and the input rule drops that copy. The copy that
matters went on through the bridge. With no agent VM on the host both rules read zero.

**Who answers for the gateway.** By default a Linux host answers ARP for any of its addresses on any interface. So two
devices answer a VM that asks for its gateway: the VNet's bridge, and the VM's own firewall bridge. A VM that took the second
answer reached nothing at all, because the rules above drop what arrives there. That was measured on a test kernel (Debian,
6.12, the default `rp_filter` 0): the VM took the wrong answer every time. So `bridge relay_agent_ports` has a second rule,
in its chain `input`: an ARP question that arrives on an agent VM's firewall bridge does not get to the host's own stack.
Only the VNet's bridge answers, and the VM cannot learn the other MAC address by asking. The counter of that rule rises in
normal use; there is no log line.

Measured on 2026-12-26 with the committed tables, in all six settings a host may have (`bridge-nf-call-iptables` 0 and 1, `rp_filter`
0, 1 and 2), each time with an empty ARP cache: 240 of 240 first connections were answered, one after half a second, the others faster.
Without the rule every first connection is lost in two of the six settings, both with `rp_filter` 0. One command repeats it on a kernel
of its own and fails when a connection is lost:

```bash
docker compose -f ansible/roles/relay_agent_outer_filter/tests/lab/compose.yaml run --rm --build lab
```

### Frames to the host itself

A Linux bridge does not forward a frame to one of the reserved group addresses `01:80:c2:00:00:02` to `:0f`. It hands it to
the host, and the incoming device is then the VM's **tap**: no firewall bridge, no VNet, and for `:0e` no hook of the bridge
either. So neither the guard above nor the second table is enough for it. Nothing an agent VM may do comes in on its tap
device, so the host takes nothing from it: the filter's second input rule drops IPv4 and IPv6, and the third table,
`arp relay_agent_arp`, drops the ARP, which no table of the family `inet` sees. The rules do not rely on the host's `rp_filter`.

The same lab sends 81 kinds of frames from the VM, in both settings of `bridge-nf-call-iptables`: none gets to the host. It
fails when one does, and also when an empty set `@agent_tap` makes no difference.

### What the table does not allow

These follow from the plan's rule list. Know them before the lease check:

- **The host cannot open a connection to a guest.** The reply arrives on the VNet and the input
  chain has no "established" rule, so it is dropped. No `ping` and no `ssh` from the host to an
  agent VM. Use the console.
- A guest cannot `ping` its gateway. Only DHCP and DNS reach the host.
- dnsmasq makes no "is this address in use" probe before an offer (`no-ping`): it would get no answer, and an address
  belongs to one VMID only.

## What this stage changes

| Where | What | When |
| --- | --- | --- |
| `/etc/relay-agent-outer/relay-agent-outer.nft`, `.sha256` | The rendered table and its hash | `staged` |
| `/etc/sysctl.d/90-relay-agent-vnet-ipv6.conf` | `disable_ipv6 = 1` for each agent VNet bridge, applied by udev when a bridge appears | `staged` |
| `/etc/systemd/system/relay-agent-outer-filter.service` | Loads the table at boot, before the network and before `pve-guests` | `staged` (installed, not enabled) |
| `/usr/local/sbin/relay-agent-outer-filter` | The read-only check and the dead-man timer | `staged` |
| The kernel's nftables ruleset | The tables `inet relay_agent_outer`, `bridge relay_agent_ports` and `arp relay_agent_arp` | `present`, under the dead-man timer |
| `net.ipv6.conf.<vnet>.disable_ipv6` | Set to 1 on this host's VNet bridge | `present` |

| It never | Why |
| --- | --- |
| runs `flush ruleset`, or touches any other table or an iptables rule | The file replaces its own tables in one transaction and names nothing else |
| writes to `/etc/pve`, changes an interface, a route or `ip_forward` | Those are S20b's and the host's |
| installs a package | `nft` and `unshare` must be there already (precondition 4) |
| keeps `pve-guests` from starting | The unit is ordered before it and is not required by it. A failed load must not keep the control planes down. A load that does not end is a failed one after 30 seconds (35 when it does not listen to the signal), and the network and the guests go on |
| removes the table when the unit is stopped | The unit has no `ExecStop`. Removing the table is an explicit act |

## What is where

| Thing | Where |
| --- | --- |
| The subnet list, the one the SDN module also reads | `kubernetes/infra/relay-agent-sdn/vnets.yaml` |
| The renderer and the rule checks | `scripts/relay_agent_outer_filter.py` |
| The rendered table, sysctl file and hash (committed once the subnets are chosen) | `ansible/roles/relay_agent_outer_filter/files/generated/` |
| The role | `ansible/roles/relay_agent_outer_filter/` |
| The check and the dead-man timer | `ansible/roles/relay_agent_outer_filter/files/relay-agent-outer-filter.py` |
| The unit | `ansible/roles/relay_agent_outer_filter/files/relay-agent-outer-filter.service` |
| The offline test | `scripts/tests/test_relay_agent_outer_filter.py` (workflow `script-tests`) |
| The role lint | `.gitea/workflows/relay-agent-outer-filter.yaml` |
| The play | `ansible/relay-agent-host.yml`, run on the host by its pull timer. There is no recipe: `just relay-agent-offline-check` reads files only |

## Decisions to record first

Record each in the pull request. None is a secret, and this stage has no credential.

| Value | Where | Who | Default in the draft |
| --- | --- | --- | --- |
| The three `/24`s, gateways and VNet ids | `vnets.yaml`, allocated in `docs/network-plan.md` | Decided | `ai-node3`: `10.66.1.0/24`, `agentv3` (allocated); `ai-node1` and `ai-node2`: `10.66.2.0/24` and `10.66.3.0/24`, `agentv1` and `agentv2` (reserved) |
| The VMIDs whose firewall bridges the table names | `identity.yaml`, `vmid` | Decided | 9100-9219 and 9300 |
| The rendered files | `files/generated/`, from `scripts/relay_agent_outer_filter.py render`, run by `.gitea/workflows/relay-agent-site-render.yaml`, which prints them as a patch for the pull request's branch | CI; whoever holds the branch applies the patch; the reviewer reads the diff | rendered |
| The host's switch | `relay_agent_host_outer_filter_state` in `ansible/host_vars/<host>.yml`: `off`, `present`, `absent` | Operator proposes, owner merges | `off` |
| `relay_agent_outer_filter_state` | The role's own state (`off`, `staged`, `present`, `absent`). The play sets it from the host's switch; nobody sets it in `host_vars` | The play | `off` |
| `relay_agent_outer_filter_vnets` | Taken from `relay_agent_vnet_dns_vnets` unless set, which the play sets when this host's bridge exists | The play | `[]` |
| Whether the load is announced as control-plane maintenance | n/a | Owner | not decided: see [Open](#open), item 2 |

The log rates, the chain priority and the names are constants of the renderer, with their reasons
beside them. Changing one is a code change and a new render.

## Preconditions

Each of these is asserted on the host by the host tier's preflight (`ansible/relay-agent-host.yml`)
or by the role itself, and the run stops where one fails. The commands below define what each
assert reads. They are kept for reading a failed assert at a host's console; they are not steps to
run.

1. **The run is the host's own**: the play is converged from a signed release tag by the host's
   pull timer. A converge from a workstation is not part of this design.
2. **The subnets are chosen and rendered.** `vnets.yaml` and the pin table are complete, the
   rendered files are committed, and the pull request is green: `script-tests` and
   `relay-agent-outer-filter`. Offline, on any machine:

   ```bash
   bash scripts/relay-agent-offline-check.sh
   ```

3. **The lease check has more of its own.** It comes after the edge change
   (`docs/runbooks/relay-agent-vm-edge-tier.md`) is merged and served, after S20c (which converges after this table, in the
   same run) and after S20b on that host.
4. **The host has what the table needs, and nothing that would flush it.** On each host:

   ```bash
   pveversion                                             # pve-manager/9.2.2
   command -v nft unshare ; nft --version                 # /usr/sbin/nft, /usr/bin/unshare
   systemctl is-enabled nftables.service 2>&1             # disabled, or not-found
   systemctl is-active nftables.service 2>&1              # inactive
   grep -n 'flush' /etc/nftables.conf 2>&1                # for the record
   nft list tables                                        # every table that exists today
   iptables -V                                            # (nf_tables) or (legacy)
   sysctl net.bridge.bridge-nf-call-iptables 2>&1
   sysctl net.ipv4.ip_forward net.ipv4.conf.vmbr0.forwarding net.ipv4.conf.vmbr0v2.forwarding
   sysctl net.ipv4.conf.all.arp_ignore net.ipv4.conf.all.rp_filter net.ipv4.conf.default.rp_filter
   sysctl net.ipv4.conf.default.forwarding
   ip -br link show type bridge | grep -E '^fwbr' ; echo "exit $?"     # every firewall bridge on this host
   ip -br addr | grep -E '^fwbr' | awk 'NF>2' ; echo "exit $?"         # no line, exit 1: none carries an address
   grep -H -E '^net[0-9]+:.*firewall=1' /etc/pve/qemu-server/*.conf /etc/pve/lxc/*.conf 2>/dev/null
   journalctl --disk-usage ; grep -v -E '^\s*(#|$)' /etc/systemd/journald.conf /etc/systemd/journald.conf.d/*.conf 2>/dev/null
   journalctl -k -o short-iso --no-pager | head -n 1                   # the oldest kernel line the host still has
   ```

   Stop if `nft` or `unshare` is missing: this role installs no package on a hypervisor, and adding
   one is a decision. Stop if `nftables.service` is enabled or active: it runs `flush ruleset`,
   which would remove this table and every iptables rule on the host; find
   out who enabled it. Stop if one of the three tables already exists. Stop if `net.ipv4.ip_forward` or
   `net.ipv4.conf.vmbr0v2.forwarding` is not 1: the answers to an agent arrive on that bridge. What `vmbr0`'s switch says does
   not matter for the agents. Record the rest: the
   `nft list tables` output is what [Read-back](#read-back) compares with.

   The four lines about `fwbr` are for [the firewall bridges](#the-firewall-bridges). `arp_ignore` and
   `rp_filter` (expected 0, and 0 or 2) say whether a guest can reach the host's stack through its
   firewall bridge at all, which the rules do not rely on. The bootstrap records the rules, the
   forwarding switches, the addresses and the routes by itself. The journal lines say how long the log evidence of this table is kept on the host
   ([Where the log lines are kept](#where-the-log-lines-are-kept)).

5. **Nothing is attached to an agent VNet** on the host. `ls /sys/class/net/<vnet>/brif/` is empty,
   or the bridge does not exist yet. The dead-man timer refuses to arm otherwise.
6. **A health baseline.** On each host:

   ```bash
   pvecm status | grep -E 'Quorate|Total votes'           # Quorate: Yes, 3 votes
   systemctl --failed --no-legend
   timeout 10 stat -f /mnt/pve/qnap-nfs >/dev/null && echo nfs-ok
   qm list | grep -E '400[123]'                           # this host's control plane: running
   iptables-save | grep -v '^#' | sed 's/\[[0-9:]*\]//' | sha256sum   # the rules, without counters
   cat /proc/sys/net/netfilter/nf_conntrack_count /proc/sys/net/netfilter/nf_conntrack_max
   ```

   From outside the host, read-only: etcd is 3 of 3 and in sync
   (`kubernetes/infra/_out/talosctl-1142.exe -n 192.168.0.41 etcd status`), and `https://<host>:8006`
   and port 22 answer.
7. **No session is needed.** The draft asked for an operator's SSH session held open through the
   load. The wrapper arms the dead-man on the host and decides on the host; if the host cannot be
   checked, the timer removes the table. On `ai-node3`, `talos-cp3`'s storage path is forwarded by
   this host, and the wrapper's health check reads that this host's control-plane VM runs.

### Why there is a dead-man timer here

The plan asks for a local dead-man timer for the SDN apply (S20b) and the firewall enable (S21c),
and does not name one for this stage. This stage loads a packet filter into the kernel of a
hypervisor whose control-plane disks are on the NAS. The table is built so that it cannot judge the
host's own traffic, and a test holds that, but no kernel of a host has loaded the file yet. So the role
**refuses to load or change the table unless a local timer is armed on the host**. The timer removes
the table and disables the unit in ten minutes unless cancelled. It needs no network, no quorum and
no API. It arms only while nothing is attached to an agent VNet, because with the table gone a VNet
is unfiltered.

## Before the pull request merges

The render is CI's: on the pull request that completes `vnets.yaml`,
`.gitea/workflows/relay-agent-site-render.yaml` runs `scripts/relay_agent_outer_filter.py render`. While the
render is missing or stale the job fails and prints a patch with `files/generated/` and the modules' lock files,
which whoever holds the branch applies
([how](relay-agent-automation.md#what-is-generated-and-is-never-typed)). Nobody
runs the renderer on a workstation. On `main` `.gitea/workflows/relay-agent-outer-filter.yaml` fails then.
`scripts/relay_agent_outer_filter.py check` fails the pull request while the committed files and
the inputs disagree, so a stale or hand-edited render cannot merge. The workflow has never run
([Open](#open), item 13).

Read `files/generated/relay-agent-outer.nft` in the diff against the table in
[What the table does](#what-the-table-does).

The earliest proof of the syntax is the role's own, on the host, in the `staged` state: it loads
the installed file in a network namespace that is thrown away, which does not touch the host's
rules:

```bash
unshare --net sh -c 'nft -f /etc/relay-agent-outer/relay-agent-outer.nft && nft -s list table inet relay_agent_outer'
```

If `nft` reports an error there, the host's run fails with nothing loaded, and the renderer is
fixed in a pull request.

## Apply

One host at a time. `ai-node3` first, and alone in the first version: the first agent VM runs
there. The table can be loaded on a host before the SDN object creates its VNet, because its rules
match interfaces by name.

**This draft requires the table loaded and enabled on every host whose VNet is applied (`apply: true`; in
the first version `ai-node3` alone), before the SDN object's first apply** (`docs/runbooks/relay-agent-sdn.md`, "The order with S20e" and
precondition 10). Otherwise a host has a VNet bridge with forwarding and no filter between
the two stages. The order reverses a dependency the plan states (S20e after S20b) and **needs the
plan owner's agreement** ([Open](#open), item 9).

What happens, in order, and what does it:

1. A pull request sets `relay_agent_host_outer_filter_state: present` in
   `ansible/host_vars/<host>.yml`, with the health inputs of that host. While
   a health input is unset the health check is red and no network change is made there.
2. The owner creates a release tag; the signer in the cluster signs it
   ([relay-agent-automation.md](relay-agent-automation.md#the-release-signature)).
3. The host's pull wrapper verifies the tag and sees that the network inputs changed: the hash of
   the rendered table is one of them. It raises the ten-minute notice, the alert
   `HostNetworkChange`, and does nothing else in that run.
4. On a later timer run, at least ten minutes and three more after the notice, the wrapper: logs the
   host's rule set; installs the packages of the DNS service, and the files and the tool on a host that never
   had them (the role's `staged` state, which ends with "Prove that the installed file loads, in a scratch
   network namespace"); runs
   `relay-agent-outer-filter deadman arm`, which refuses while anything is attached to an agent
   VNet; and converges. The role refuses with "the dead-man timer is not armed" otherwise, loads
   the table and sets `disable_ipv6` on the VNet bridge.
5. The wrapper's health check needs three good readings in a row.
6. **Green:** `relay-agent-outer-filter deadman cancel`, a second converge that enables the unit
   at boot, runs the check with `--require-enabled`, enables the DNS service at boot and installs
   and arms the deadline stop, and the tag is recorded as applied. Until then the table is on trial:
   no agent VM may start, and the journal says so. At the end the wrapper takes a new reading of the host's other
   rules, the one R0 compares with.
   **Red, or a failed converge:** the timer is not cancelled. It fires in ten minutes and removes
   the table, with no network, no quorum and no API. The release is marked blocked on that host
   and is not tried again: a newer tag is needed.
   Either way the wrapper logs the rule set again with what moved in it, and the alert
   `HostNetworkChange` fires once more, phase `after`, with the outcome.
7. After the SDN object creates a VNet on a host where the table is already loaded, the next
   release tag converges with the VNet named: the bridge is new, and `disable_ipv6` must read 1 on
   it.

Nobody raises the notice, arms a timer or holds a session open.

### The hand steps this replaces

The draft had a hand procedure of nine steps. The table keeps their numbers, because
[Not proved](#not-proved) refers to them. Whether the wrapper carries every read of a step is checked
in `docs/runbooks/relay-agent-host-pull.md` and its tests. A read it lacks is a gap to report
there. It is not a reason to run the step by hand.

| Old step | What it read or did | Now owned by |
| --- | --- | --- |
| 0. Baseline | Precondition 6, kept in a file for steps 5 and 7 | The wrapper records the hash of `/etc/network/interfaces` before the converge; see step 5 for what it does not record |
| 1. Stage: files only | The state `staged`, a dry run with `--check --diff` and a converge from the workstation; the two hashes; `check-file`; the unit disabled and inactive | The wrapper's `stage` phase, on the host; the role's scratch-namespace proof. Nothing runs from a workstation |
| 2. Read the table as `nft` reads it | The listing from a scratch namespace, against [What the table does](#what-the-table-does) | The role's check compares the kernel's table with the file. The reading against the design is the review of the rendered diff |
| 3. Arm the dead-man timer | `attached`, `deadman arm`, `deadman status`, the timer line | The wrapper, on the host |
| 4. Load | The state `present` and a converge within the ten minutes | The wrapper, in the same run as the arm |
| 5. The host is alive | The reads [below](#5-what-the-drafts-step-5-read) | The wrapper's health check, which reads **less**: see below. A red check is never cancelled |
| 6. Cancel the timer | `deadman cancel`, `deadman status`, the journal of the dead-man unit | The wrapper, only after three good readings |
| 7. Enable at boot | A further converge; `is-enabled`; `Before=` lists `pve-guests.service` and `network-pre.target`; the check with `--require-enabled` | The wrapper's second converge, in the same run |
| 8. The other hosts | Steps 0 to 7 again; `--vnet` after the SDN object creates the bridge | One pull request and one signed tag per host. Not in the first version |

### 5. What the draft's step 5 read

The wrapper's health check reads, on the host: corosync is quorate, the default gateway answers,
each storage mount answers, pveproxy answers on 127.0.0.1, this host's control-plane VM runs, and
`/etc/network/interfaces` has the hash it had before
(`docs/runbooks/relay-agent-host-pull.md`).

**That the table changed nothing else is the tool's own check**, in the same run:

- `deadman arm` records every other rule of the host (nft and iptables, without counters) and the
  forwarding switches (`ip_forward`, `all`, `vmbr0`, and that of each network card, so the storage
  link's too) in `/var/lib/relay-agent-outer-filter/rules-at-arm.txt`. The switches of other devices
  are not in it: they come and go with the guests;
- while the timer is armed, the role's `check` right after the load and the wrapper's
  `deadman cancel` after the health readings read them again, and read the table's counters.
  Nothing is attached to an agent VNet then, so every counter must be zero;
- a difference or a count fails the check and **refuses the cancel**. The timer then removes the
  table, and the release is blocked on that host.

The reading is sorted by table and chain. The rules of one chain stay in their order, because that is what a packet
meets. The order of the tables and chains only says when each was made, and pve-firewall and Docker make theirs again at
any time. At the end of each good release the wrapper takes a new reading (`relay-agent-outer-filter record`) and logs what
moved since the last one (`other rules|` in its journal). So R0 asks what changed since that release, not since the
timer was armed months ago.

**One program takes the reading and another one judges it.** The wrapper arms the timer with the program that lies on the
host. Then the converge lays down the one of the new release, and that one compares. So a release that loads a new table has
to read exactly what the release before it read: one switch more ends its trial red, although nothing has moved. A change of
the reading comes with a release that leaves the table as it is. That one arms no timer, and at its end it takes the first new
reading. `test_the_reading_is_the_one_of_the_program_that_lies_on_the_hosts` holds this. It is also why `vmbr0v2` is not among
the switches yet, although the answers to the agents arrive there: it comes with the next release that loads no new table.
Until then the operator reads that switch before a release that loads a table ([Preconditions](#preconditions), point 4).

The chains pve-firewall writes per guest (`PVEFW-`, `GROUP-`, `tap<vmid>...`) are left out of the
comparison: they come and go with the guests. The reads below are for an incident at the host's
console; nobody runs them for an apply.

```bash
pvecm status | grep -E 'Quorate|Total votes'                  # Quorate: Yes, 3 votes
timeout 10 stat -f /mnt/pve/qnap-nfs >/dev/null && echo nfs-ok
systemctl --failed --no-legend                                # as in the baseline
iptables-save | grep -v '^#' | sed 's/\[[0-9:]*\]//' | sha256sum   # equal to the baseline
nft list tables                                               # the baseline plus `inet relay_agent_outer`, `bridge relay_agent_ports` and `arp relay_agent_arp`
{ nft list table inet relay_agent_outer; nft list table bridge relay_agent_ports; nft list table arp relay_agent_arp; } | grep -c 'packets [1-9]'  # 0, and no error
journalctl -k --since -10min | grep -c 'relay-agent-outer'                    # 0
cat /proc/sys/net/netfilter/nf_conntrack_count /proc/sys/net/netfilter/nf_conntrack_max
relay-agent-outer-filter check --vnet <vnet> ; echo "exit $?" # 0 failed; exit 0 (no --vnet before the SDN object)
```

From outside the host, the draft also read that etcd is 3 of 3 and in sync and that 8006 and 22
answer. A host cannot read those about itself.

The two zero counts are the proof that the three tables judge none of the host's traffic: with no agent VM,
no packet may have matched a rule. A non-zero count means a rule sees traffic that is not an agent's. The counters say it for
every rule that drops; the journal does not, because the two ARP rules write no line.

## The lease check

Plan S20e: with the outer table loaded and `pve-firewall` still stopped or disabled, a test VM
obtains and renews a lease in the `/24`.

**Nobody creates that VM by hand.** The test VM is the one the pool object makes while
`test_vm_enabled` is true ([relay-agent-automation.md](relay-agent-automation.md), "The gates"),
in the build pool, holding no secret. `kubernetes/apps/relay-agent-jobs/parity-probe-job.yaml` drives
the checks from inside it through the guest agent and stores the result; the next plan destroys
the VM.

**The edge change (S20d) comes first, never after.** Without it a VM reaches `192.168.2.51` as its host's LAN address, which
the edge trusts like any device of the LAN, and it would be served every internal name. This table cannot help: it sees an
address and a port, not a name.

The draft's hand procedure had six steps. The table keeps their numbers, because
[Not proved](#not-proved) refers to them.

| Old step | What it read or did | Now owned by |
| --- | --- | --- |
| 1. Before | `pve-firewall status` is `disabled/running`; the check with `--require-enabled` exits 0 | The host tier's run; the datacenter firewall is not enabled in the first version |
| 2. Create the test VM | A stock live image, on the console, outside every pool | The pool object's test VM, a linked clone of the template |
| 3. In the guest | An address of the `/24`; the gateway as route and resolver; link-local IPv6 only; a renewal; `relay.chifor.me` resolves to `192.168.2.51`; the internet answers; the gateway does not answer a ping; the host's 8006 and a LAN address time out | The network rows of R0 and of R1: what must answer and what must not. A row that connects proves a lease, its gateway and its resolver. **Read by nobody**: the renewal, the absence of a routable IPv6 address, the ping of the gateway |
| 4. The same again through a firewall bridge | The NIC with `firewall=1`; from the guest, the host's LAN address on-link and a LAN address through the bridge's MAC; all three attempts time out, with `drop:` lines showing `IN=fwbr<vmid>i0` | The template's NIC has the flag, so every clone sits behind `fwbr<vmid>i0` and the R0 network rows and the R1 gate run through it. The attempts that need a hand-made route or neighbour entry have no object yet; see [Open](#open), item 11 |
| 5. On the host | The lease and the renewal in the journal of `relay-agent-vnet-dns`; the DHCP and DNS counters above 0; `new:` lines with the guest's address, not the host's; `drop:` lines for the refused attempts | The counters: the Jobs read them before and after the network rows ([The watch](#the-watch)). **The lease, the renewal and the lines are read by nobody**: they stay in the host's own journal ([Where the log lines are kept](#where-the-log-lines-are-kept)) |
| 6. Destroy it | The VM is gone; nothing is attached; its firewall bridge is gone | The pool object's next plan, after `test_vm_enabled` is false |

What must hold, whoever reads it:

- the lease and its renewal carry the guest's MAC, and the `new:` lines show the guest's address,
  which proves the log is taken before SNAT;
- the gateway answers DHCP and DNS and nothing else; the host's own address and every LAN address
  time out;
- these are spot checks. The full negative list, and its rerun with `pve-firewall` stopped, is
  S25a.

## The negative probe

The acceptance of the network, for R0 and for every later release:

> From an agent VM and the probe VM (and the build VM) no connection to `192.168.2.36` on any port, and none to
> the LAN, `192.168.0.0/23` and `192.168.2.0/24`, other than `192.168.2.51` tcp 443.

| Part | Held by |
| --- | --- |
| The rendered table lets none through, whatever the address in a VNet, the port, the protocol or the state | `scripts/tests/test_relay_agent_outer_filter.py`: every address of the three `/24`s to the registry, and every address of the LAN's `/23` and `/24` |
| No rule of the first version allows it, at the edge or in a pin | `scripts/edge/agent_pins.py` refuses the registry's address as a pin; the outer filter refuses an accept that covers it |
| On the running host, from inside a VM | The probe Jobs of `kubernetes/apps/relay-agent-jobs`: a list of addresses and ports that must not answer, and the edge, which must ([relay-agent-jobs.md](relay-agent-jobs.md)). A probe tries ports, it cannot try all 65535: the table's own test is what covers the rest |
| The attempts are dropped HERE | The Jobs read this table's counters before and after the rows ([The watch](#the-watch)). Every group of targets has the rule that must have counted it, with the number of attempts, which are one packet each. A connection that failed and was not counted did not reach this table, and proves nothing about it |

The probe fails when one connection succeeds. It is not accepted with an exception: the fix is a rule here.

A connection that does not come about can have other reasons: the target is off, or somebody else answered with a reset.
So a refused connection counts only together with the counters, and two more rules must have counted nothing: those that
drop an answer from where no agent VM may reach. One rule counts for hundreds of targets, so its number has to come out
exactly: each attempt is one packet ([why](relay-agent-jobs.md#the-network-rows)), and no target can hide one that sent
none. The proof holds only while the Proxmox firewall is off, as it is in the first
version: once it is on, it drops first, and these counters stay where they are.

## The watch

`relay-agent-outer-filter watch`, every half minute, by a timer of its own (`relay-agent-outer-filter-watch.timer`; the
role starts it in the state `present`). The Jobs of the cluster have no way to a host, so the host tells them, in
node_exporter's textfile directory:

| Metric `relay_agent_outer_filter_…` | What |
| --- | --- |
| `rule_packets{table,chain,rule}` | How many packets each rule has counted. `rule` is its text without the word `counter` |
| `loaded`, `table_id` | Whether all three tables are loaded, and a number for the table's file (48 bits of its sha256). The Jobs know the committed one |
| `boot_order` | 1 when systemd has the unit enabled, before `network-pre.target` and before `pve-guests`, and the network after that target, and no timer has fired since it was last armed. Read, not tried: a reboot of this host is not worth the proof |
| `host_rules{when}`, `host_rule_lines{when}` | One number for ALL OTHER packet rules and forwarding switches of the host: at the last reading (`armed`: when the timer was last armed, or the last good release ended), and now. Equal numbers, equal rules. The text itself stays on the host (`/var/lib/relay-agent-outer-filter/rules-at-arm.txt`) |
| `drill_vmid`, `drill_seconds{run}`, `drill_table_id{run}` | [The drill](#the-drill). `-1` second: the VM was not stopped |
| `read_timestamp_seconds` | When. What cannot be read is not written, and the last numbers get old: the Jobs take no old reading |

### The drill

Is it true that a VM is stopped when this table is gone? R0 asks that of the running host, once, and no hand does it:

1. A pull request sets `relay_agent_host_outer_drill: true` in `ansible/host_vars/ai-node3.yml`, once the table is switched
   on, and a release carries it ([act 41](relay-agent-automation.md#the-acts-in-order)). The tests take it for no other host.
   It is a change of the host's network, with its ten-minute notice. The Job of R0 waits until the host says so
   (`probe_waiting`, `drill_not_armed`).
2. After the network rows and the tools, while the test VM still runs, the Job writes the word `relay-outer-drill=<run>` into
   that VM's description. A run whose network rows or counters did not hold asks for no drill: it is over.
3. The watch sees it. It goes on only when VM and run are the ones the host's configuration names (`test_vm.vmid` and
   `runs.probe` of `site.yaml`, as the release holds them), nothing else is on an agent
   VNet, the dead-man timer is not armed, the last one did not fire, and no release is being applied. It deletes the
   tables and waits.
4. The guard of the deadline stop finds the table gone, twice, a minute apart, and stops the VM.
5. The watch loads the tables again: when the VM is off, after three minutes, and after every other end (`ExecStopPost`).
   It writes the seconds. The Job reads them, takes the word out of the description and fails the run when the VM was not
   stopped in 180 seconds, or when any other rule of the host is not what it was.
6. **The drill is over by itself.** That run gets no second one, however the first ended, also after a restart of the host
   (`/var/lib/relay-agent-outer-filter/drill.json`). The host takes the tables away for nobody any more and says
   `drill_vmid` 0. The R1 gate makes no VM for its network rows before that (`drill_still_armed`). No release is needed for it; the switch
   goes back to `false` with a later one (act 42), before the first VM that holds a credential.

**Another run of R0 needs another release**, if it has to make a drill: the host knows the run's name only from its release. The Job
waits for that release by its number ([a new run](relay-agent-jobs.md#the-parity-probe-r0)).

**During the drill the test VM has no outer filter.** It holds no secret, and it is the only VM there. Without the table
there is no address translation either, so nothing beyond this host answers it; the ports of this host itself
do. The alert of a tripped guard fires, and is right. A run is drilled once: a second try of the same run finds
the answer of the first.

## Read-back

Record per host in `results/s20e-outer.md` in the relay repository
(`docs/plans/2026-12-25-vm-provider/results/`):

- the plan's measure: `nft list table inet relay_agent_outer` matches the rendered file. The record
  is the output of `relay-agent-outer-filter check --vnet <vnet> --require-enabled`, which compares
  the kernel's table with the file loaded in a scratch namespace, and the hash of the file against
  the commit;
- `cat /proc/sys/net/ipv6/conf/<vnet>/disable_ipv6` is 1 on each VNet bridge;
- the timer shown active before the load (step 3) and cancelled after the checks (step 6);
- `pvecm status` quorate, etcd 3 of 3, NFS answering, the `iptables-save` hash and the conntrack
  count, before and after;
- the zero counts of step 5, the two firewall-bridge counters, and every `IN=fwbr` line with its
  reading;
- precondition 4's `fwbr`, `arp_ignore`, `rp_filter` and journal lines;
- the lease check: the lease and the renewal from the journal, the counters, the `new:` and `drop:`
  lines, the firewall-bridge pass (step 4: the three timeouts, the neighbour line, the
  `IN=fwbr<vmid>i0` lines), and the destroy.

## Reading the logs

```bash
journalctl -k --no-pager | grep 'relay-agent-outer new: '    # IN=<vnet> OUT=vmbr0v2 SRC=<guest> DST= PROTO= DPT=
journalctl -k --no-pager | grep 'relay-agent-outer drop: '
journalctl -k --no-pager | grep 'relay-agent-outer registry: '   # an attempt to reach the LAN registry
nft list chain inet relay_agent_outer forward_from_agent | grep drop_registry   # how many packets, in all
nft list table inet relay_agent_outer                        # the counters, per rule
```

A `drop:` line while the Proxmox firewall is enabled means the inner layer let something through
that this table stopped. Treat it as a finding. The table sits after the iptables filter chains for
that reason.

Any `registry:` line, and a counter of that rule above 0, is a finding outside
[the negative probe](#the-negative-probe), which causes a known number of them: something in that guest looks for
the LAN registry. `SRC=` names the guest.

A `drop:` line with `IN=fwbr...` is [the firewall-bridge guard](#the-firewall-bridges), and so an
agent VM's. With a broadcast or multicast `DST=` it is the host's copy of the guest's broadcast. With
a unicast `DST=` the guest addresses the host or the LAN through its firewall bridge: an attempt to
get round the VNet rules, and a finding whatever the inner layer says.

A `drop:` line with `IN=tap<vmid>i<n>` is [a frame to the host itself](#frames-to-the-host-itself): that VM sent IP to one of
the reserved group addresses. Nothing an agent VM may do does that, so it is a finding too. An ARP frame sent that way shows
only in the counter of `arp relay_agent_arp`.

### Where the log lines are kept

The plan says the `new:` and `drop:` lines are "shipped by the existing journal shipper". **In this
draft they are not: the lines stay in the host-local journal, kept for as long as the host's
journald keeps them, and nothing alerts on a drop.** The shipper is the `journal_ship` role
(Grafana Alloy to Loki). It runs on the two reviewer VMs only (`ansible/reviewers.yml`);
`ansible/site.yml` does not apply it to the Proxmox hosts, and this draft does not add it, because
on a hypervisor it adds a vendor apt repository and a listener, which is the owner's decision in a
pull request of its own. The same holds for S20c's `log-dhcp` lease lines.

This is a recorded deviation from the plan's S20e and S20c "Delivers", for the owner to accept or
close before S25a, whose attribution row depends on these logs:

- **accept it**: the retention is what precondition 4 read (`journalctl --disk-usage`, the
  `journald.conf` settings, the oldest kernel line). Write the number of days in
  `results/s20e-outer.md`, and add "outer-layer and lease logs are host-local, kept N days, lost
  with the host, no alert" to S27a's residual list;
- **close it**: a pull request, approved by the owner, that adds `journal_ship` to the `pve_nodes`
  play of `ansible/site.yml`, off by default per host as the other draft roles are, matching kernel
  lines that begin `relay-agent-outer ` and the unit `relay-agent-vnet-dns.service`. Then this section
  and S20c's "Reading a lease" say "shipped", and S25a reads the evidence from Loki.

Until one is chosen, read the evidence on the host, and copy the lines into the results file in the
same window: they are not anywhere else.

## Changing the rules later

A change to the renderer or its inputs is a new render in the pull request, and the file's hash
changes. That hash is one of the host's network inputs, so the next signed tag goes through the
whole protocol on each host: notice, wait, arm, replace the file and the table together in one
`nft` transaction, health check, cancel. The timer arms only while
nothing is attached to an agent VNet, so every agent VM on the host is stopped first; the hub does
that, not a person at a console ([Open](#open), item 4).

**A host that loses its power during the trial boots with none of the three tables**, neither the new ones nor those it had
before: from the moment the role disables the unit until a converge enables it again. The role disables it before it replaces
the file, and only a converge after `deadman cancel` enables it, once the tables in the kernel are proved equal to the file. In
the seconds between the arming and that moment the old file is still there with its unit, and the boot loads the old tables. So
a boot never loads what nobody has judged. The host itself loses nothing by it: none of its own traffic needs these tables. No
agent VM is on it, since the timer arms only while nothing is attached, and none starts by itself (`onboot: 0`).

What becomes of the release is another question. While the timer was armed it counts as failed there, as after a timer that
fired, and the next one loads the tables under a timer again. Once the wrapper has noted the cancel it does not: the next run
of the wrapper finds the tables gone and loads the same release again, with a notice and under a timer.

A table that is gone while its file is there (somebody deleted one of the three) is loaded again by the next run, with the
notice and under the timer like any change. A read that `nft` does not answer is not taken for that: the run stops.

A table that someone changed by hand, with the file unchanged, is a difference the role's check
reports on the next run, and the D14 guard stops the pool's VMs on it.

## If the timer fired

The table is gone, the unit is disabled and stopped, and
`/var/lib/relay-agent-outer-filter/fired` holds the time. Nothing was attached to a VNet when the
timer was armed. **Attach nothing now.**

```bash
relay-agent-outer-filter deadman status                      # NOT ARMED; it FIRED at ...
journalctl -u relay-agent-outer-filter-deadman.service --no-pager | tail -n 20
nft list table inet relay_agent_outer 2>&1                   # No such file or directory
```

`deadman cancel` ends an armed timer with 0 only when all three tables are loaded and stay. When one is not loaded it ends
with 1 and `NOT cancelled`, and the timer goes on. With no timer armed and none fired it ends with 3 and has judged nothing.
When the timer has fired it ends with 1 and says `it FIRED`: in the same second, while the timer's program still runs, and
from then on until the next `deadman arm`.
`deadman status` says `ARMED` until that program is over: a moment, or at least 45 seconds when the unit could not be
stopped. When systemd or `nft` does not answer, `cancel` ends with 2 and `UNREADABLE`, and nothing is known: the timer
may still fire. Ask again, or let it fire.

1. Run the baseline of precondition 6 and the etcd read. Find out which line of step 5 was wrong,
   or why the session was lost.
2. The release is marked blocked on the host and is not tried again, so nothing loads the table
   until a newer tag. Leave it so until the cause is known; to keep a host out, a pull request
   takes the table out as under [Rollback](#rollback), with the switches that go with it.
3. A reboot does not bring the table back, and two things hold that alone: the unit has a condition
   on the file `fired` and does not run while it is there, whoever starts it; and no other unit starts
   it (`relay-agent-vnet-dns.service` asks for it with `Requisite`, so it does not run either). Do not
   remove the file by hand: the next release's `deadman arm` does, once the new timer runs. It also takes the
   mark of a drill whose tables could not be loaded again (`drill-running`), so that the watch loads none behind that timer.
4. If S20b has applied on this host, its VNet now has no outer filter. Keep it empty; S20b's
   runbook has the removal.

## Rollback

**Every agent VM on the host is stopped first**, and the test VM. Without the table a VNet forwards
to everything its host can route to.

**By code.** One pull request changes the host's switches that go together, because the play refuses the table's alone:
`relay_agent_host_outer_filter_state: absent`, `relay_agent_host_vnet_dns_state: absent` (its service needs the table) and
`relay_agent_host_outer_drill: false`. The deadline stop follows the table by itself. A signed host tag carries
it ([relay-agent-automation.md](relay-agent-automation.md), "Teardown order", step 5). The
role refuses while anything is attached to an agent VNet or the timer is armed. It leaves the
table gone and `/etc/relay-agent-outer`, the unit, the sysctl file and the tool absent, and
`nft list tables` as in precondition 4. `disable_ipv6` stays 1 on a bridge that exists; nothing
turns IPv6 back on for an agent VNet. A later pull request sets the switches to `off`; the table's may be `off` only when
the host's row in `kubernetes/infra/relay-agent-sdn/vnets.yaml` has no `apply: true` any more.

**On the host, at once.** This is the one act at a host's console that this page keeps, because it
must work with no network, no quorum and no forge. **Two programs of the host load the tables again, and both stop before the
deletes**: its own pull, which sees within minutes that a table is gone and needs no new tag for it, and
[the watch](#the-watch), which gives a drill its tables back. The stop of the watch does that at once, so a delete before it
would not hold. The watch's timer starts again at the end: without it node_exporter goes on serving the last numbers, and
those say that the tables are loaded.

```bash
systemctl stop relay-agent-host-pull.timer
systemctl is-active relay-agent-host-pull.service            # inactive; else wait for the end of that run
systemctl stop relay-agent-outer-filter-watch.timer relay-agent-outer-filter-watch.service   # a drill loads its tables again now, not later
rm -f /var/lib/relay-agent-outer-filter/drill-running        # the mark of a drill whose tables could not be loaded
relay-agent-outer-filter attached ; echo "exit $?"           # exit 0
nft 'delete table inet relay_agent_outer'                    # one command for each: one that is gone already stops none
nft 'delete table bridge relay_agent_ports'
nft 'delete table arp relay_agent_arp'
systemctl disable --now relay-agent-outer-filter.service
nft list tables                                              # none of the three
systemctl start relay-agent-outer-filter-watch.timer         # it loads nothing now, and its numbers say that they are gone
```

Then record it and make the repository agree, by the pull request and the tag of "By code". Only then
`systemctl start relay-agent-host-pull.timer`: with the old release, its next run loads the table again. A reboot starts the
timer too.

**To the rules of an earlier commit.** Revert the render in a pull request, then
[Changing the rules later](#changing-the-rules-later). A host never goes back to an older release
tag: the revert is a new commit and a new, higher tag.

Once the host guard of D14 is armed it stops the pool's VMs when this table is missing or
different. That is its purpose; a rollback of this stage then stops every agent VM on the host.

## What the next stages take from this one

| Stage | What |
| --- | --- |
| D14, S35 | The guard runs `/usr/local/sbin/relay-agent-outer-filter check --require-enabled --sha256 <hash>`, with the hash of `files/generated/relay-agent-outer.sha256`. Exit 0 pass, 1 fail, 2 unreadable. It reads; it runs `nft -f` only inside a scratch namespace |
| S21c | Read `nft list tables` before and after the firewall enable: all three tables must still be there, and `iptables -t raw -S PREROUTING` is in S20b's notes |
| S21e | The journal lines of `relay-agent-outer-filter.service` and `pve-guests.service` after the reboot, and the check |
| S25a | Every negative row again with `pve-firewall` stopped; the `drop:` lines and the counters are the evidence that this table made the decision. **One row S25a does not have and needs:** an agent VM (NIC `firewall=1`) with `pve-firewall` stopped, `ip route add 192.168.0.<host>/32 dev <if>` in the guest, then `curl -k https://192.168.0.<host>:8006` and a LAN address through the firewall bridge's MAC; both must time out with a `drop:` line showing `IN=fwbr...`. Its normal rows send traffic through the default gateway and never use this path. The lease check, step 4, is the same test on a stock image. The attribution row reads the logs from the host's journal unless the shipper decision ([Where the log lines are kept](#where-the-log-lines-are-kept)) says otherwise |
| S20b, later applies | After any SDN apply: the check on every host. An apply reloads host networking, and a new bridge gets `disable_ipv6` from udev |

## CI

- `script-tests` runs `scripts/tests/test_relay_agent_outer_filter.py` on every pull request: the
  plan's measure (a missing rule fails; an accept with no destination fails, the DHCP rule
  excepted), the decisions on sample packets, the tool and the role.
- `relay-agent-outer-filter` runs yamllint, an Ansible syntax check and ansible-lint on the role,
  and `scripts/relay_agent_outer_filter.py check`. It has never run. Its version pins are the ones
  `relay-agent-vnet-dns.yaml` uses. It does not run `nft`: see [Open](#open), item 5.
- `relay-agent-host-tier` lints the host tier's play and its three roles and runs their offline
  tests. It does not render the table.
- `just relay-agent-offline-check` runs the offline tests locally. No workflow converges a host.

## Choices made in this draft

- **One file for the three hosts.** The plan words it as "a static nftables table per host". Each
  host gets the same table, which names all three VNets. The rules for another host's VNet match
  nothing there. One file is one thing to review and one hash for D14, and it still filters if a
  VNet ever appears on the wrong host.
- **Interfaces by name, not by index**, so the table loads before the bridges exist and survives a
  bridge being removed and created again by an SDN apply.
- **Priority 10, after the iptables filter chains.** A drop is final in either order. After, the
  drop counters show what the inner layer let through.
- **Stateless on the way out, stateful on the way in.** No accept needs "established" without a
  destination, so the plan's CI rule holds with the single DHCP exemption.
- **No `ExecStop`, and the unit is not required by `pve-guests`.** Both are explained in the unit
  file.
- **A dead-man timer and a `staged` state**, which the plan does not ask for here.
- **`disable_ipv6` through `sysctl.d` and udev**, plus a direct write for a bridge that exists.

## Not proved

Each of these is an assumption of the draft. The step that settles it is named.

| Assumption | Settled by |
| --- | --- |
| The rendered file is valid nftables syntax on the host's `nft` | Step 1, the scratch-namespace proof. Loaded once in a throwaway VM, never on a host |
| A drop in this table is final whatever `pve-firewall` or iptables accept (plan A5, marked as inference) | S25a, the rerun with `pve-firewall` stopped, and the `drop:` lines |
| `nft -s list table` prints the same text for the kernel's table and for the file loaded in a scratch namespace, and leaves the counters out | Step 4: the role's check. If it reports a difference right after a load, the comparison is wrong, not the table |
| `nft` and `unshare` are on a Proxmox VE 9.2.2 host and `nftables.service` is not enabled | Precondition 4 |
| Neither `pve-firewall`, an SDN apply (`ifreload -a`) nor `proxmox-firewall` removes a table it does not own | The check after S20b's next apply and after S21c |
| For traffic sent to its gateway, the incoming interface of a guest's packet at the forward and input hooks is the VNet bridge, also when the NIC has `firewall=1` and sits behind a `fwbr` bridge | The lease check: step 3 (no flag), then step 4's first two lines (with the flag): the lease, DNS and the internet still work |
| A guest behind a `fwbr` bridge can reach the host's IP stack with `IN=fwbr...` by addressing the bridge's MAC. Seen on a test kernel (6.12), not on a host; there the guest also learnt that MAC by ARP, which the second table now stops | Precondition 4 (the sysctls), and the lease check, step 4: the neighbour line and the `IN=fwbr<vmid>i0` drop lines. If the neighbour line reads `FAILED` and no line appears, the path is closed by something else on this host and the rule is a guard only |
| `nft` accepts a named set of type `ifname` with `flags interval` and prefix elements (`"fwbr9100i*"`), and prints it the same way for the kernel's table and for the scratch one. From the nftables release notes (1.0.3 and later; Proxmox VE 9 is on Debian 13), not read on a host | Step 1, the scratch-namespace proof: a refusal stops the run with nothing loaded |
| `nft -s list ruleset` and `iptables-save` print the same text twice while nobody changes a rule | The first `deadman cancel`. If they do not, the cancel is refused and the timer removes the table: the safe side |
| `nft list table` prints each rule as the file has it but for the counter's numbers, so that the watch's `rule` is the text the Jobs ask for | R0: a rule that is not reported under its name fails the run (`not counted at all`) |
| With `bridge-nf-call-iptables` on, frames bridged on `vmbr0` or `vmbr0v2` pass this table's forward chain untouched | Step 5: the two zero counts |
| SNAT happens after the forward hook, so the log shows the guest's address | The lease check, step 4 |
| The unit, ordered before `network-pre.target`, loads at boot (the kernel loads `nf_tables`, conntrack and the log module on demand that early) and before `pve-guests` | S21e |
| udev applies `sysctl.d` to a bridge when it appears, and the `-` prefix is accepted | Step 8, after S20b creates a VNet on a host that already has the file; S21e |
| The transient timer survives the end of the SSH session that armed it | Step 3, `list-timers` from a second session |
| The wrapper arms the timer, loads, checks and cancels in one run on the host, and a red check leaves the timer to fire | The host tier's tests offline (`docs/runbooks/relay-agent-host-pull.md`); the first `present` run on `ai-node3` |
| A host can judge its own health well enough to cancel: the reads of step 5 that need a view from outside (etcd, 8006 and 22 from the LAN) are not available to it | If the owner wants the outside view before the cancel, the wrapper needs a second source; not designed |
| The R1 gate Job's rows cover step 3 and step 5 of the old lease check | `docs/runbooks/relay-agent-jobs.md`; the first gate run |

## Open

1. **The log lines are not shipped: host-local journal only, no alert.** A recorded deviation from
   the plan's "shipped by the existing journal shipper", with the two ways to settle it, in
   [Where the log lines are kept](#where-the-log-lines-are-kept). The owner chooses before S25a.
2. **Is the load a control-plane maintenance window?** The plan lists four OA4 windows and this is
   not one. The draft treats it with the same care. The owner says whether it is announced as one;
   doing the first load inside S20b's window is the simple answer.
3. **This table is about the agent VNets and nothing else.** A forward rule for other traffic would sit
   on the control plane's storage path and needs its own decision.
4. **Changing a rule means stopping the host's agent VMs**, because the timer arms only while
   nothing is attached. A timer that restores the previous table would lift that; it was left out
   to keep the fired state simple. For the same reason a boot during the trial loads none, and not the
   previous one.
5. **`nft` does not parse the file in CI.** That step would need `nft`
   and a network namespace inside a job container, which this estate's runners are not known to
   allow. The file was loaded once in a throwaway VM; a later change rests on review until the next
   `staged` run on a host, where the role loads the file in a scratch namespace.
6. **The log limits are for the whole table.** A guest that floods new connections hides other
   guests' `new:` lines while it does. Per-source limits need an nftables meter and were left out.
7. **The host cannot reach a guest over the network** ([What the table does not
   allow](#what-the-table-does-not-allow)). It follows the plan's rule list. If an operator flow
   needs it, the rule to add is "established, to the gateway address", and it needs the plan's CI
   exemption widened.
8. `ansible/site.yml` no longer lists this role (nor the DNS role or the deadline stop). The host tier
   runs it from `ansible/relay-agent-host.yml`; the role's test refuses it in the general play, where
   a full run from a workstation would converge it without the wrapper's notice, arm, check and cancel.
9. **The order with S20b.** This draft loads the table on a host before S20b's first apply of its VNet
   ([Apply](#apply)), which reverses the plan's stated dependency. The plan owner agrees, or keeps
   the plan's order with the `brif` read named there.
10. **Closed: the firewall-bridge guard judges an agent VM's `fwbr` only.** The first draft matched
    `fwbr*`, every guest's. The set now names the agent, build and template VMIDs. An agent VM made
    with a VMID outside the bands of `identity.yaml` would not be covered by the guard; the provider's
    own band check and the deadline stop's guard are what refuse such a VM.
11. **Two attempts of the firewall-bridge pass have no object.** Since the template's NIC carries
    `firewall=1` (the relay provider starts nothing without it), every agent VM is behind
    `fwbr<vmid>i0` from the first version on, although the datacenter firewall is off. The set
    `@agent_fwbr` names those bridges for the agent, test and template VMIDs, and the network rows of
    the probe and the gate run through them. What no row tries is a guest that is root and makes its
    own route or neighbour entry: the host's LAN address on-link, and a LAN address through the
    bridge's MAC. The guard rules refuse both by the offline test only, until a row of a gate tries
    them.
12. **Closed, for the table and for the SDN apply.** The tool compares the host's other rules and the
    forwarding switches around the load and reads the counters, and refuses the cancel
    ([step 5](#5-what-the-drafts-step-5-read)). Proxmox writes no rule at the SDN apply (`snat = false`),
    and `relay-agent-sdn-guard` compares the full rules, this table included, and the switches around it
    ([relay-agent-host-pull.md](relay-agent-host-pull.md), "What an SDN apply may change, and what it
    may not").
13. **The render workflow has never run.** `.gitea/workflows/relay-agent-site-render.yaml`
    renders the table on a pull request and prints it, with everything else that is generated, as one patch.
    Unconfirmed on this forge: that the patch comes out of the job's log as it went in. The next run of the
    job says so: it renders again and compares.
14. **Closed: the counters are read.** That a refused attempt was refused by this table, and not by a route that was
    missing, is in the counters, and the Jobs read them before and after the network rows ([The watch](#the-watch)). The
    log lines in the journal of `ai-node3` are still read by nobody.
