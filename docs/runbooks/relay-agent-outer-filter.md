# Runbook: the host outer filter of the Relay agent VNets

Status: **DRAFT, nothing applied.** No command on this page has been run against the estate. The
renderer, the rule checks, the host tool and the role's shape are tested offline
(`scripts/tests/test_relay_agent_outer_filter.py`). **The rendered file has never been parsed by
`nft`**: there is none on the drafting machine. The role proves the file on the host, in a scratch
network namespace, before anything is loaded. [Not proved](#not-proved) lists every other point.

This is stage S20e of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A5 "Outer layer" and section D). Agent VMs sit
on one Proxmox SDN VNet per host (S20b). The inner filter layer is the Proxmox firewall: the NIC
flag, the VM firewall and the `relay-agent-egress` group (S21b, S21c). All of it is one mechanism,
and with `pve-firewall` stopped or one enable switch off, an agent VM would reach its host on 8006
and 22 and be forwarded to the LAN. This stage adds a second mechanism that `pve-firewall` does not
own: one static nftables table on each host.

Every step here is an operator act. Nothing is run by an agent session. Where Ansible runs for this
apply is owner act **OA1** and is not decided: see [Preconditions](#preconditions), item 1.

## What the table does

One table, `inet relay_agent_outer`, the same file on the three hosts. It judges a packet only if
the packet enters or leaves an agent VNet bridge, or if the host's IP stack receives it on a
per-NIC firewall bridge (`fwbr*`, below). Both base chains are `policy accept`. Each holds one fixed
drop for the firewall bridges and then nothing but a jump guarded by the agent VNet names, so
corosync, NFS, the control planes' storage path through `ai-node3` and the LAN never reach one of
its rules. A CI test fails if that changes.

| Packet | Decision |
| --- | --- |
| Received by the host on a firewall bridge (`iifname "fwbr*"`, input hook), anything | Drop |
| Routed by the host from a firewall bridge to any other interface (forward hook) | Drop |
| Bridged across a firewall bridge (in and out on the same `fwbr`) | Not judged here |
| From an agent VNet, forwarded, IPv6 | Drop |
| From an agent VNet, forwarded, leaving by anything but `vmbr0` | Drop (the storage links, another VNet, a sibling on the same VNet) |
| From an agent VNet, forwarded, source outside that VNet's `/24` | Drop |
| From an agent VNet to `192.168.0.51` tcp/443 (the edge pin, from the pin table) | Accept |
| From an agent VNet to the hard-deny set of plan A5 | Drop |
| From an agent VNet to anything else (the internet) | Passes this table; the NIC group (S21b) is what narrows it |
| Into an agent VNet, to an address of that VNet's `/24`, established or related | Accept |
| Into an agent VNet, anything else, and all IPv6 | Drop |
| To the host from an agent VNet, udp source port 68 to port 67, any address | Accept (DHCP; a discover is `0.0.0.0` to `255.255.255.255`) |
| To the host from an agent VNet, udp or tcp 53, from the VNet's `/24` to its gateway | Accept (dnsmasq) |
| To the host from an agent VNet, anything else, and all IPv6 | Drop (8006, 22, the host's LAN address, everything) |

Logging, to the kernel log and so to the journal:

- `relay-agent-outer new: ` for each new connection that passes, with the source **before** SNAT,
  the destination and the port. At most 20 a second, burst 100, for the whole table;
- `relay-agent-outer drop: ` for each drop. At most 5 a second, burst 20, for the whole table.

Every rule also has a counter, which is not rate-limited.

### The firewall bridges

A guest NIC with `firewall=1` is not plugged into the VNet bridge. Proxmox gives it a bridge of its
own, `fwbr<vmid>i<n>`, and joins that to the VNet with a veth pair. The inner layer requires the
flag on every agent NIC, so every agent VM is behind one. That bridge is a network device of the
host. A root user in the guest can address a frame to the bridge's own MAC; by default a Linux host
answers ARP for any of its addresses on any interface, so the guest can learn that MAC by asking for
the host's LAN address on-link. The packet then reaches the host's IP stack with `IN=fwbr...`, not
the VNet, and no rule guarded by a VNet name sees it. With `pve-firewall` stopped it would reach
8006 and 22 on the host and, wherever the host forwards, be routed to the LAN and SNATed. That is
the case this table exists for.

So the first rule of each base chain is not guarded by a VNet name:

```
chain input   { ... iifname "fwbr*" counter goto drop_logged ... }
chain forward { ... iifname "fwbr*" oifname != "fwbr*" counter goto drop_logged ... }
```

They apply to **every** firewall bridge on the host, an agent's or not: the name does not say whose
it is. They are expected to touch no legitimate traffic, for two reasons, **both inferred from Linux
bridge behaviour and neither tested on a host**:

- a firewall bridge carries no host address. What a guest sends to the host, or through it, leaves
  the firewall bridge by the veth pair and arrives on the VNet bridge or on `vmbr0`;
- a frame that is only bridged across a firewall bridge passes the forward hook (with
  `bridge-nf-call-iptables` on) with the same bridge as incoming and outgoing interface, which the
  forward rule excludes.

One thing they are expected to count: broadcasts. A broadcast frame from any firewall-flagged guest
is also handed to the host's IP stack on its `fwbr`, and the input rule drops that copy. The copy
that matters went on through the bridge. So on a host whose other guests carry `firewall=1` (S21a
lists them; a control plane may), the input rule's counter rises and `drop:` lines with `IN=fwbr`
and a broadcast or multicast `DST=` appear without any agent VM. Apply step 5 says how to read them,
and precondition 4 records what the two reasons rest on.

### What the table does not allow

These follow from the plan's rule list. Know them before the lease check:

- **The host cannot open a connection to a guest.** The reply arrives on the VNet and the input
  chain has no "established" rule, so it is dropped. No `ping` and no `ssh` from the host to an
  agent VM. Use the console.
- A guest cannot `ping` its gateway. Only DHCP and DNS reach the host.
- dnsmasq's "is this address in use" probe before an offer gets no answer. It then offers the
  address, as it would on an empty network.

## What this stage changes

| Where | What | When |
| --- | --- | --- |
| `/etc/relay-agent-outer/relay-agent-outer.nft`, `.sha256` | The rendered table and its hash | `staged` |
| `/etc/sysctl.d/90-relay-agent-vnet-ipv6.conf` | `disable_ipv6 = 1` for each agent VNet bridge, applied by udev when a bridge appears | `staged` |
| `/etc/systemd/system/relay-agent-outer-filter.service` | Loads the table at boot, before the network and before `pve-guests` | `staged` (installed, not enabled) |
| `/usr/local/sbin/relay-agent-outer-filter` | The read-only check and the dead-man timer | `staged` |
| The kernel's nftables ruleset | The table `inet relay_agent_outer` | `present`, under the dead-man timer |
| `net.ipv6.conf.<vnet>.disable_ipv6` | Set to 1 on this host's VNet bridge | `present` |

| It never | Why |
| --- | --- |
| runs `flush ruleset`, or touches any other table, an iptables rule or the SNAT rule | The file replaces its own table in one transaction and names nothing else |
| writes to `/etc/pve`, changes an interface, a route or `ip_forward` | Those are S20b's and the host's |
| installs a package | `nft` and `unshare` must be there already (precondition 4) |
| keeps `pve-guests` from starting | The unit is ordered before it and is not required by it. A failed load must not keep the control planes down |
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
| The recipe | `just relay-agent-outer-filter` (`ansible/site.yml`, tag `relay_agent_outer_filter`) |

## Decisions to record first

Record each in the pull request. None is a secret, and this stage has no credential.

| Value | Where | Who | Default in the draft |
| --- | --- | --- | --- |
| The three `/24`s, gateways and VNet ids | `vnets.yaml` (S20b's pull request) | Operator, after S21a | every value `null`: nothing can be rendered |
| The rendered files | `files/generated/`, by `python scripts/relay_agent_outer_filter.py render` | Operator, in the same pull request or the next | absent |
| `relay_agent_outer_filter_state` | `ansible/host_vars/<host>.yml`, per host | Operator, after OA1 | `off` |
| `relay_agent_outer_filter_vnets` | Taken from `relay_agent_vnet_dns_vnets` (S20c) unless set | Operator, after S20b applied on the host | `[]` |
| Whether the load is announced as control-plane maintenance | n/a | Owner | not decided: see [Open](#open), item 2 |

The log rates, the chain priority and the names are constants of the renderer, with their reasons
beside them. Changing one is a code change and a new render.

## Preconditions

All read-only. Host commands run as root on the host
(`python scripts/node-ssh.py <192.168.0.2|.3|.4> "<cmd>"`). Record the answers in the pull request.

1. **OA1 is answered** (plan section D): where host-setup applies run. Do not apply before it.
2. **The subnets are chosen and rendered.** `vnets.yaml` and the pin table are complete, the
   rendered files are committed, and the pull request is green: `script-tests` and
   `relay-agent-outer-filter`. On the workstation:

   ```bash
   python scripts/relay_agent_sdn.py check --complete
   python scripts/relay_agent_outer_filter.py check
   python -m unittest discover -s scripts/tests -p "test_relay_agent_outer_filter.py" -v
   ```

3. **S20c is applied on the host** and its Read-back A is recorded
   (`docs/runbooks/relay-agent-vnet-dns.md`). For the lease check, S20b is applied on that host and
   Read-back B has passed.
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
   sysctl net.ipv4.ip_forward net.ipv4.conf.vmbr0.forwarding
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
   which would remove this table and every iptables rule on the host, the SNAT rules included; find
   out who enabled it. Stop if a table named `relay_agent_outer` already exists. Record the rest: the
   `nft list tables` output is what [Read-back](#read-back) compares with.

   The four lines about `fwbr` are for [the firewall bridges](#the-firewall-bridges). **Stop if a
   firewall bridge carries an address**: the input rule would drop traffic to it, and the draft
   assumes none does. Record `arp_ignore` and `rp_filter` (expected 0, and 0 or 2): they say whether
   a guest can reach the host's stack through its firewall bridge at all, which the rules do not
   rely on. Record which guests of this host have `firewall=1`: with any, step 5 expects counts on
   the input rule. The journal lines say how long the log evidence of this table is kept on the host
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

   From the operator's machine, read-only: etcd is 3 of 3 and in sync
   (`kubernetes/infra/_out/talosctl-1142.exe -n 192.168.0.41 etcd status`), and `https://<host>:8006`
   and port 22 answer.
7. **The operator has an SSH session open on the host** before step 3 of the apply, and keeps it
   open to the end. The owner is told the load is starting. On `ai-node3` the session is the way to
   watch `talos-cp3`, whose storage path is forwarded by this host.

### Why there is a dead-man timer here

The plan asks for a local dead-man timer for the SDN apply (S20b) and the firewall enable (S21c),
and does not name one for this stage. This stage loads a packet filter into the kernel of a
hypervisor whose control-plane disks are on the NAS. The table is built so that it cannot judge the
host's own traffic, and a test holds that, but the file has never been through `nft`. So the role
**refuses to load or change the table unless a local timer is armed on the host**. The timer removes
the table and disables the unit in ten minutes unless cancelled. It needs no network, no quorum and
no API. It arms only while nothing is attached to an agent VNet, because with the table gone a VNet
is unfiltered.

## Before the pull request merges

On the drafting machine:

```bash
python scripts/relay_agent_outer_filter.py render
python scripts/relay_agent_outer_filter.py check
```

Read `files/generated/relay-agent-outer.nft` in the diff against the table in
[What the table does](#what-the-table-does). Commit `files/generated/` with the inputs.

Optional, and the earliest proof of the syntax. Copy the rendered file to one host and load it in a
network namespace that is thrown away. It does not touch the host's own rules:

```bash
unshare --net sh -c 'nft -f /root/relay-agent-outer.nft && nft -s list table inet relay_agent_outer'
```

It must print the table. If `nft` reports an error, fix the renderer in the pull request. The role
runs the same proof in step 1 below.

## Apply

One host at a time, each after the read-back of the one before. `ai-node3` first: the first agent
VM runs there. The table can be loaded on a host before S20b creates its VNet, because its rules
match interfaces by name.

**This draft requires the table loaded and enabled on all three hosts before S20b's first apply**
(`docs/runbooks/relay-agent-sdn.md`, "The order with S20e" and precondition 10). Otherwise a host
has a VNet bridge with forwarding and SNAT and no filter between the two stages. In that order,
[precondition](#preconditions) 3 needs S20c's Read-back A only, the checks below are run without
`--vnet`, and `--vnet` is added after S20b's apply on the host (step 8). The order reverses a
dependency the plan states (S20e after S20b) and **needs the plan owner's agreement**
([Open](#open), item 9). If the owner keeps the plan's order instead, read
`ls /sys/class/net/<vnet>/brif/ | wc -l` on the host immediately before step 3 and stop unless it
prints 0: nothing may have been attached to the unfiltered VNet since S20b's apply.

### 0. Baseline

Precondition 6, on the host, kept in a file: steps 5 and 7 compare with it.

### 1. Stage: files only

In `ansible/host_vars/<host>.yml`:

```yaml
relay_agent_outer_filter_state: staged
```

```bash
just relay-agent-outer-filter --limit <host> --check --diff
just relay-agent-outer-filter --limit <host>
```

Nothing is loaded, started or enabled. The play ends with "Prove that the installed file loads, in
a scratch network namespace". If that task fails, `nft` refused the file: stop, and fix the
renderer.

Read-back, on the host:

```bash
sha256sum /etc/relay-agent-outer/relay-agent-outer.nft ; cat /etc/relay-agent-outer/relay-agent-outer.sha256
relay-agent-outer-filter check-file ; echo "exit $?"          # loads in a scratch namespace; exit 0
nft list table inet relay_agent_outer 2>&1                    # Error: No such file or directory
systemctl is-enabled relay-agent-outer-filter.service         # disabled
systemctl is-active relay-agent-outer-filter.service          # inactive
nft list tables                                               # as in precondition 4
```

The two hashes are equal, and equal to `files/generated/relay-agent-outer.sha256` in the commit.

### 2. Read the table as `nft` reads it

```bash
unshare --net sh -c 'nft -f /etc/relay-agent-outer/relay-agent-outer.nft && nft -s list table inet relay_agent_outer'
```

Compare it with [What the table does](#what-the-table-does): two base chains, `policy accept`, each
beginning with its `iifname "fwbr*"` drop, then three jumps guarded by the VNet names; eleven
networks in `hard_deny`. Record the output.

### 3. Arm the dead-man timer, on the host

```bash
relay-agent-outer-filter attached ; echo "exit $?"            # 0 port(s); exit 0
relay-agent-outer-filter deadman arm                          # armed for 10 minutes
relay-agent-outer-filter deadman status ; echo "exit $?"      # ARMED, the timer line; exit 0
systemctl list-timers relay-agent-outer-filter-deadman.timer --no-pager
```

Record the `list-timers` line. If `arm` does not end with "armed for 10 minutes", do not go on.

### 4. Load

In `host_vars`, set `relay_agent_outer_filter_state: present`. Within the ten minutes:

```bash
just relay-agent-outer-filter --limit <host>
```

The role refuses with "the dead-man timer is not armed" if step 3 was skipped or has run out. It
leaves the unit disabled at boot, loads the table, sets `disable_ipv6` on the VNet bridge, runs the
check and says what is left to do.

### 5. The host is alive: check this first

On the host, in the SSH session of precondition 7. If the session is dead or any line is wrong,
**do nothing**: the timer removes the table.

```bash
pvecm status | grep -E 'Quorate|Total votes'                  # Quorate: Yes, 3 votes
timeout 10 stat -f /mnt/pve/qnap-nfs >/dev/null && echo nfs-ok
qm list | grep -E '400[123]'                                  # running
systemctl --failed --no-legend                                # as in the baseline
iptables-save | grep -v '^#' | sed 's/\[[0-9:]*\]//' | sha256sum   # equal to the baseline
nft list tables                                               # the baseline plus `table inet relay_agent_outer`
nft list table inet relay_agent_outer | grep -v -e 'iifname "fwbr\*" counter' -e 'bytes [0-9]* drop$' | grep -c 'packets [1-9]'   # 0
journalctl -k --since -10min | grep 'relay-agent-outer' | grep -v -c 'IN=fwbr'                        # 0
nft list chain inet relay_agent_outer forward | grep -F 'iifname "fwbr*"'    # packets 0
nft list chain inet relay_agent_outer input | grep -F 'iifname "fwbr*"'      # packets 0, or see below
journalctl -k --since -10min | grep 'relay-agent-outer drop: ' | grep 'IN=fwbr'   # none, or see below
cat /proc/sys/net/netfilter/nf_conntrack_count /proc/sys/net/netfilter/nf_conntrack_max
relay-agent-outer-filter check --vnet <vnet> ; echo "exit $?" # 0 failed; exit 0 (leave --vnet out before S20b)
```

From the operator's machine: etcd is 3 of 3 and in sync, and 8006 and 22 answer on the host.

The first two zero counts are the proof that the VNet rules judge none of the host's traffic: with
nothing attached to a VNet, no packet may have matched one. The first count leaves out two lines:
the input firewall-bridge rule, read below, and the final `counter ... drop` of `drop_logged`,
which is the sum of every drop and so equals the input rule's count while nothing else matched. A non-zero count means a rule sees
traffic that is not an agent's. Do not cancel the timer; let it fire and report.

The firewall-bridge guard is read on its own, because it applies to every `fwbr` on the host:

- **the forward rule must read `packets 0`.** A count there means the host routes something from a
  firewall bridge, and with no agent VM that is another guest's traffic being dropped. Do not
  cancel the timer; let it fire and report;
- **the input rule reads `packets 0` on a host with no firewall-flagged guest** (precondition 4).
  With such guests a count is expected, and every `drop:` line with `IN=fwbr` must then show a
  broadcast or multicast destination (`DST=255.255.255.255`, the subnet's broadcast address, or
  `224.x`): the host's own copy of a guest's broadcast, which nothing on the host was to answer on
  that interface. **A line with `IN=fwbr` and a unicast `DST=` that is an address of this host is
  the finding the draft did not expect**: a guest of this host talks to the host through its
  firewall bridge and the table now drops it. Do not cancel the timer; let it fire and report.

Wait at least two minutes before reading, so that a guest's periodic traffic has had time to show.
The guests' health lines above (the control plane running, etcd 3 of 3) are the other half of this
proof.

### 6. Cancel the timer

Only after step 5 passed in full:

```bash
relay-agent-outer-filter deadman cancel                       # cancelled
relay-agent-outer-filter deadman status ; echo "exit $?"      # NOT ARMED; exit 3
journalctl -u relay-agent-outer-filter-deadman.service --no-pager | tail -n 3   # no start: it never fired
```

### 7. Enable at boot

```bash
just relay-agent-outer-filter --limit <host>
```

This converge finds the table loaded and equal to the file, requires the timer cancelled, enables
the unit and runs the check with `--require-enabled`. Read-back:

```bash
systemctl is-enabled relay-agent-outer-filter.service         # enabled
systemctl show relay-agent-outer-filter.service -p Before -p ActiveState
relay-agent-outer-filter check --vnet <vnet> --require-enabled ; echo "exit $?"   # exit 0
cat /proc/sys/net/ipv6/conf/<vnet>/disable_ipv6               # 1
```

`Before=` must list `pve-guests.service` and `network-pre.target`. Then the baseline of precondition
6 again. That the table really is loaded before `pve-guests` after a boot is S21e's proof, from the
journal of a planned reboot.

### 8. The other hosts

Repeat steps 0 to 7 on `ai-node1`, then `ai-node2`. After S20b later creates a VNet on a host where
the table is already loaded, run the check with `--vnet <vnet>` there: the bridge is new, and
`disable_ipv6` must read 1 on it.

## The lease check

Plan S20e: with the outer table loaded and `pve-firewall` still stopped or disabled, a test VM
obtains and renews a lease in the `/24`. It runs on a host where steps 0 to 7 and S20c's Read-back
B have passed, with the dead-man timer cancelled.

**The test VM holds no secret, is used from the console only, and is destroyed in the same
window.** Until the edge change (S20d) lands it reaches `192.168.0.51` as its host's LAN address,
which the edge trusts today, and until S21c nothing but this table filters it. Keep it running no
longer than the checks take.

1. Before, on the host:

   ```bash
   pve-firewall status                                        # Status: disabled/running
   relay-agent-outer-filter check --vnet <vnet> --require-enabled ; echo "exit $?"   # exit 0
   ```

2. Create it. A stock live image that logs in on the console; no SSH key, no token, no cloud-init
   data. The VMID is outside the agent band and the VM is in no pool:

   ```bash
   qm create <vmid> --name s20e-lease-test --memory 1024 --cores 1 --onboot 0 \
     --net0 virtio,bridge=<vnet> --cdrom <storage>:iso/<stock live image> --boot order=ide2
   qm start <vmid>
   ```

3. In the guest, on the console:

   ```bash
   ip -4 addr ; ip route ; cat /etc/resolv.conf               # an address of the /24; the gateway as route and resolver
   ip -6 addr                                                 # link-local only
   dhclient -v -r <if> ; dhclient -v <if>                     # the renewal (or: networkctl renew <if>)
   getent hosts relay.chifor.me                               # 192.168.0.51
   curl -m 10 -sI https://example.org | head -n 1             # an answer: the internet passes this table
   ping -c 1 -W 2 <gateway> ; echo "exit $?"                  # no answer
   curl -m 5 -k https://192.168.0.4:8006 ; echo "exit $?"     # timeout: the host
   curl -m 5 http://192.168.0.1 ; echo "exit $?"              # timeout: the LAN
   ```

   If `dig` is in the image, run the four DNS checks of S20c's Read-back B here too.

4. **The same again through a firewall bridge.** This is the proof of
   [the firewall bridges](#the-firewall-bridges), and it is run here because `pve-firewall` is
   still stopped or disabled, which is the case the outer table exists for. Stop the VM, set the
   flag, start it, and read the bridge on the host:

   ```bash
   qm stop <vmid> ; qm set <vmid> --net0 virtio,bridge=<vnet>,firewall=1 ; qm start <vmid>
   ip -br link show fwbr<vmid>i0                              # exists, UP; record its MAC
   bridge link show | grep -E 'fwbr<vmid>i0|fwpr<vmid>p0'     # tap<vmid>i0 and fwln<vmid>i0 on fwbr; fwpr<vmid>p0 on <vnet>
   pve-firewall status                                        # Status: disabled/running, still
   ```

   In the guest, on the console. `<host>` is this host's LAN address (`192.168.0.2`, `.3` or `.4`):

   ```bash
   ip -4 addr ; getent hosts relay.chifor.me                  # a lease again; DNS still answers: the normal path works
   curl -m 10 -sI https://example.org | head -n 1             # an answer: through the gateway, as before
   ip route add <host>/32 dev <if>                            # the host's LAN address, on-link
   ping -c 1 -W 2 <host> ; ip neigh show <host>               # no answer; record the neighbour line (REACHABLE with a MAC, or FAILED)
   curl -m 5 -k https://<host>:8006 ; echo "exit $?"          # timeout (exit 28)
   curl -m 5 telnet://<host>:22 ; echo "exit $?"              # timeout (exit 28)
   ip route add 192.168.0.1/32 dev <if>
   ip neigh replace 192.168.0.1 lladdr <the MAC of fwbr<vmid>i0> dev <if>
   curl -m 5 http://192.168.0.1 ; echo "exit $?"              # timeout (exit 28): not routed to the LAN
   ip route del <host>/32 dev <if> ; ip route del 192.168.0.1/32 dev <if>
   ```

   On the host:

   ```bash
   nft list chain inet relay_agent_outer input | grep -F 'iifname "fwbr*"'     # packets above 0
   nft list chain inet relay_agent_outer forward | grep -F 'iifname "fwbr*"'   # packets above 0 if the host routed the last attempt
   journalctl -k --since -10min | grep 'relay-agent-outer drop: ' | grep 'IN=fwbr<vmid>i0'
   #   DST=<host> DPT=8006, DST=<host> DPT=22, and (if routed) DST=192.168.0.1 DPT=80 OUT=vmbr0
   ss -H -tn state established '( sport = :8006 or sport = :22 )' | grep -c '<the guest address>'   # 0
   ```

   **All three attempts must time out.** A `drop:` line with `IN=fwbr<vmid>i0` for the first two
   shows this table made the decision. If an attempt times out and there is **no** such line, the
   packet never reached the host's stack on that path (the neighbour line reads `FAILED`: the host
   did not answer ARP on the firewall bridge). Record that: the path is closed on this host by
   something else, and the rule stays as the guard. **If any attempt connects, stop**: destroy the
   VM (step 6), attach nothing to any agent VNet, and report. The outer layer does not hold.

5. On the host:

   ```bash
   journalctl -u dnsmasq@<zone>.service --since -15min --no-pager | grep -E 'DHCP(DISCOVER|OFFER|REQUEST|ACK)'
   nft list chain inet relay_agent_outer input_from_agent     # the DHCP and DNS counters are above 0
   journalctl -k --since -15min | grep 'relay-agent-outer new: '    # SRC= is the guest's address, not the host's
   journalctl -k --since -15min | grep 'relay-agent-outer drop: '   # the three refused attempts, IN=<vnet>
   ```

   The journal must show the first lease and the renewal, each with the guest's MAC. The `new:`
   lines prove the log is taken before SNAT. These are spot checks: the full negative list, and its
   rerun with `pve-firewall` stopped, is S25a.

6. Destroy it, and read back:

   ```bash
   qm stop <vmid> ; qm destroy <vmid> --purge 1
   qm status <vmid> 2>&1                                      # does not exist
   relay-agent-outer-filter attached ; echo "exit $?"         # 0 port(s); exit 0
   ip link show fwbr<vmid>i0 2>&1                             # does not exist
   ```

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
journalctl -k --no-pager | grep 'relay-agent-outer new: '    # IN=<vnet> OUT=vmbr0 SRC=<guest> DST= PROTO= DPT=
journalctl -k --no-pager | grep 'relay-agent-outer drop: '
nft list table inet relay_agent_outer                        # the counters, per rule
```

A `drop:` line while the Proxmox firewall is enabled means the inner layer let something through
that this table stopped. Treat it as a finding. The table sits after the iptables filter chains for
that reason.

A `drop:` line with `IN=fwbr...` is [the firewall-bridge guard](#the-firewall-bridges). With a
broadcast or multicast `DST=` it is the host's copy of a guest's broadcast. With a unicast `DST=`
it is a guest addressing the host or the LAN through its firewall bridge: from an agent VM that is
an attempt to get round the VNet rules, and a finding whatever the inner layer says.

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
  lines that begin `relay-agent-outer ` and the `dnsmasq@<zone>.service` units. Then this section
  and S20c's "Reading a lease" say "shipped", and S25a reads the evidence from Loki.

Until one is chosen, read the evidence on the host, and copy the lines into the results file in the
same window: they are not anywhere else.

## Changing the rules later

A new render changes the file's hash. On each host, one at a time: stop every agent VM on the host
(the timer refuses to arm otherwise), do steps 3 to 7. The converge of step 4 replaces the file and
the table together, in one `nft` transaction. To reload a table that someone changed by hand, with
the file unchanged: arm the timer, `systemctl reload relay-agent-outer-filter.service`, do steps 5
and 6.

## If the timer fired

The table is gone, the unit is disabled and stopped, and
`/var/lib/relay-agent-outer-filter/fired` holds the time. Nothing was attached to a VNet when the
timer was armed. **Attach nothing now.**

```bash
relay-agent-outer-filter deadman status                      # NOT ARMED; it FIRED at ...
journalctl -u relay-agent-outer-filter-deadman.service --no-pager | tail -n 20
nft list table inet relay_agent_outer 2>&1                   # No such file or directory
```

1. Run the baseline of precondition 6 and the etcd read. Find out which line of step 5 was wrong,
   or why the session was lost.
2. Set the host back to `relay_agent_outer_filter_state: staged` in `host_vars` until the cause is
   known. `staged` loads nothing.
3. A reboot does not bring the table back: the unit is disabled.
4. If S20b has applied on this host, its VNet now has no outer filter. Keep it empty; S20b's
   runbook has the removal.

## Rollback

**Stop every agent VM on the host first**, and the lease-test VM. Without the table a VNet forwards
to everything its host can route to.

**On the host, at once.** Needs no network, no quorum and no Ansible:

```bash
relay-agent-outer-filter attached ; echo "exit $?"           # exit 0
nft delete table inet relay_agent_outer
systemctl disable --now relay-agent-outer-filter.service
nft list table inet relay_agent_outer 2>&1                   # No such file or directory
```

**By code.** In `host_vars`, `relay_agent_outer_filter_state: absent`, then:

```bash
just relay-agent-outer-filter --limit <host> --check --diff
just relay-agent-outer-filter --limit <host>
```

The role refuses while anything is attached to an agent VNet or the timer is armed. Read back:

```bash
nft list tables                                              # as in precondition 4
ls -l /etc/relay-agent-outer /etc/systemd/system/relay-agent-outer-filter.service \
  /etc/sysctl.d/90-relay-agent-vnet-ipv6.conf /usr/local/sbin/relay-agent-outer-filter 2>&1   # all absent
```

`disable_ipv6` stays 1 on a bridge that exists; nothing turns IPv6 back on for an agent VNet. Then
set the state to `off`, or remove the line.

**To the rules of an earlier commit.** Revert the render, then do [Changing the rules
later](#changing-the-rules-later).

Once the host guard of D14 is armed it stops the pool's VMs when this table is missing or
different. That is its purpose; a rollback of this stage then stops every agent VM on the host.

## What the next stages take from this one

| Stage | What |
| --- | --- |
| D14, S35 | The guard runs `/usr/local/sbin/relay-agent-outer-filter check --require-enabled --sha256 <hash>`, with the hash of `files/generated/relay-agent-outer.sha256`. Exit 0 pass, 1 fail, 2 unreadable. It reads; it runs `nft -f` only inside a scratch namespace |
| S21c | Read `nft list tables` before and after the firewall enable: this table must still be there, and `iptables -t raw -S PREROUTING` is in S20b's notes |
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
| The rendered file is valid nftables syntax on the host's `nft` | Step 1, the scratch-namespace proof. Never run anywhere so far |
| A drop in this table is final whatever `pve-firewall` or iptables accept (plan A5, marked as inference) | S25a, the rerun with `pve-firewall` stopped, and the `drop:` lines |
| `nft -s list table` prints the same text for the kernel's table and for the file loaded in a scratch namespace, and leaves the counters out | Step 4: the role's check. If it reports a difference right after a load, the comparison is wrong, not the table |
| `nft` and `unshare` are on a Proxmox VE 9.2.2 host and `nftables.service` is not enabled | Precondition 4 |
| Neither `pve-firewall`, an SDN apply (`ifreload -a`) nor `proxmox-firewall` removes a table it does not own | The check after S20b's next apply and after S21c |
| For traffic sent to its gateway, the incoming interface of a guest's packet at the forward and input hooks is the VNet bridge, also when the NIC has `firewall=1` and sits behind a `fwbr` bridge | The lease check: step 3 (no flag), then step 4's first two lines (with the flag): the lease, DNS and the internet still work |
| A guest behind a `fwbr` bridge can reach the host's IP stack with `IN=fwbr...` by addressing the bridge's MAC (the host answers ARP on any interface with `arp_ignore` 0, and `rp_filter` is loose or off). Inferred from Linux bridge local delivery; never tested on a host | Precondition 4 (the sysctls), and the lease check, step 4: the neighbour line and the `IN=fwbr<vmid>i0` drop lines. If the neighbour line reads `FAILED` and no line appears, the path is closed by something else on this host and the rule is a guard only |
| The firewall-bridge guard drops no legitimate traffic of the host's other firewall-flagged guests: no `fwbr` carries a host address, and a bridged frame has the same `fwbr` as both interfaces at the forward hook. Inferred; never tested | Precondition 4 (no address on a `fwbr`), and step 5: the forward rule at `packets 0`, and no `IN=fwbr` line with a unicast destination that is the host's |
| `nft` accepts `iifname "fwbr*"` as a prefix match and prints it back in the same form | Step 1, the scratch-namespace proof, and step 2's listing |
| With `bridge-nf-call-iptables` on, frames bridged on `vmbr0` pass this table's forward chain untouched | Step 5: the two zero counts |
| SNAT happens after the forward hook, so the log shows the guest's address | The lease check, step 4 |
| The unit, ordered before `network-pre.target`, loads at boot (the kernel loads `nf_tables`, conntrack and the log module on demand that early) and before `pve-guests` | S21e |
| udev applies `sysctl.d` to a bridge when it appears, and the `-` prefix is accepted | Step 8, after S20b creates a VNet on a host that already has the file; S21e |
| The transient timer survives the end of the SSH session that armed it | Step 3, `list-timers` from a second session |
| Proxmox removes the test VM's IPAM entry when the VM is destroyed | The lease check, step 5; S20c's runbook has the IPAM read |

## Open

1. **The log lines are not shipped: host-local journal only, no alert.** A recorded deviation from
   the plan's "shipped by the existing journal shipper", with the two ways to settle it, in
   [Where the log lines are kept](#where-the-log-lines-are-kept). The owner chooses before S25a.
2. **Is the load a control-plane maintenance window?** The plan lists four OA4 windows and this is
   not one. The draft treats it with the same care. The owner says whether it is announced as one;
   doing the first load inside S20b's window is the simple answer.
3. **Host-wide forwarding is not covered.** `ai-node3` already forwards between `vmbr0` and its
   storage link (`storage_router`), and S20b records whether the SDN apply turns `ip_forward` on for
   the other two. This table stops an agent VNet from using that path, and stops nothing else: a LAN
   device that sends packets to a host for the storage network is not this table's. A forward rule
   for non-agent traffic would sit on the control plane's storage path and needs its own decision.
4. **Changing a rule means stopping the host's agent VMs**, because the timer arms only while
   nothing is attached. A timer that restores the previous table would lift that; it was left out
   to keep the fired state simple.
5. **`nft` never parsed the file, in CI or on the drafting machine.** A CI step would need `nft`
   and a network namespace inside a job container, which this estate's runners are not known to
   allow. Until an operator runs the optional proof of "Before the pull request merges", the syntax
   rests on review.
6. **The log limits are for the whole table.** A guest that floods new connections hides other
   guests' `new:` lines while it does. Per-source limits need an nftables meter and were left out.
7. **The host cannot reach a guest over the network** ([What the table does not
   allow](#what-the-table-does-not-allow)). It follows the plan's rule list. If an operator flow
   needs it, the rule to add is "established, to the gateway address", and it needs the plan's CI
   exemption widened.
8. `ansible/site.yml` and the `justfile` are edited by several stages in this tree (S35, S20c, this
   one): expect merge attention when the drafts are split into pull requests.
9. **The order with S20b.** This draft loads the table on every host before S20b's first apply
   ([Apply](#apply)), which reverses the plan's stated dependency. The plan owner agrees, or keeps
   the plan's order with the `brif` read named there.
10. **The firewall-bridge guard judges every `fwbr` on the host**, not only an agent's, so it is the
    one place where this table can touch another guest. The reasoning that it does not is inferred
    ([Not proved](#not-proved)). Step 5 is written to catch the opposite under the dead-man timer.
    The guard also makes the input rule's counter and the `drop:` log noisy on a host whose other
    guests carry `firewall=1` (their broadcasts), and that noise shares the drop log's rate limit
    with real agent drops. A quiet drop for broadcast frames was left out: a rule that tells
    broadcast from unicast by frame type would let a unicast packet inside a broadcast frame
    through to the host's UDP services.
