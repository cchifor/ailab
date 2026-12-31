# Runbook: DHCP and DNS for the agent VNet of a Proxmox host

Status: **DRAFT, nothing applied.** No command on this page has been run against the estate. The
listener check, the service and the role's shape are tested offline (`scripts/tests/test_relay_agent_vnet_dns.py`).
What `apt` and `systemd` do on the estate's Proxmox VE 9.2.2 is not, and [Not proved](#not-proved) lists every such
point.

This is stage S20c of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A5 "Network and egress" and "DNS", and
section D). Agent VMs sit on a Proxmox SDN Simple zone with one VNet and one /24 per host. A service of this estate's own,
`relay-agent-vnet-dns.service`, runs dnsmasq on that VNet's bridge: it gives each VM its address over DHCP, and it
answers DNS on the VNet gateway address, the only resolver an agent VM may use.

**It installs a package on a hypervisor: `dnsmasq-base`, on `ai-node3` only**, by the signed host release and never by
hand. dnsmasq is installed on none of the three hosts today (operator, 2026-12-26). S20b (the SDN module) comes after.

## Why Proxmox's own DHCP is not used

A zone with `dhcp: dnsmasq` changes every host of the cluster, not only its own. The reload that an SDN apply starts on
each host first asserts that the package `dnsmasq` is installed, and stops with an error before it reloads the network
when it is not (pve-network 1.6.5, `PVE/Network/SDN/Dhcp.pm`, `regenerate_config`, and `Dhcp/Dnsmasq.pm`,
`assert_dnsmasq_installed`; the same in 1.6.16). `ai-node1` and `ai-node2` have no agent VNet and get no package. With no
zone that has `dhcp`, the same function returns quietly and the reload goes on.

So the zone has neither `dhcp` nor `ipam` (`kubernetes/infra/relay-agent-sdn/guard.tf`), and the check on the host fails
when any zone of the cluster gets `dhcp`. Two more things follow from the same source:

- the unit is **not** named `dnsmasq@...`. On a host that has the package `dnsmasq`, every network reload stops all units
  of that name, whatever the zones say;
- only `dnsmasq-base` is installed: the program, with no unit. The package `dnsmasq` adds a unit that listens on every
  interface. That unit is masked all the same, for the day somebody installs the other package.

## The address of a VM

**It follows from the VMID.** The n-th VMID of `kubernetes/infra/relay-agent-identity/identity.yaml` (agent band, build
band, template) has the n-th address from `dhcp_start` on. On `ai-node3` that is `9100` to `9199` at `10.66.1.100` to
`.199`, `9200` to `9219` at `.200` to `.219`, and `9300` at `.220`. Nobody records an address, and it is known before the
VM exists.

What the service reads is the MAC address of the VM's card `net0`, from its configuration in `/etc/pve`. dnsmasq gives a
card it knows its own address and answers no other card. Every two seconds the service looks again: a new VM, a
destroyed one or a VMID with another card is in effect within seconds, and no old lease keeps an address.

| What Proxmox's DHCP and address management gave | What does it now |
| --- | --- |
| A fixed address per card, from its IPAM | The VMID gives the address; `/etc/pve` gives the card |
| The address in the VM's record (`pvesh get /cluster/sdn/ipams/pve/status`) | `relay-agent-vnet-dns show` on the host, or the rule above |
| A VM start waits for a free address | Nothing to wait for: there is one address per VMID, and a test holds the range to the VMIDs |
| Nothing: a guest is root and can set any address | The outer table lets each VM send from the address of its VMID only ([relay-agent-outer-filter.md](relay-agent-outer-filter.md)) |

The service runs dnsmasq only while the VNet's bridge, with the gateway's address on it, **and** the outer table are
there. When the table goes, no VM gets an address or a name any more, and the deadline stop stops the VMs. When a network
reload takes the bridge away and brings it back, dnsmasq is stopped and started again, also when that is over before the
service looks, which it does every two seconds: the journal then says `the bridge <vnet> was made anew`. When `/etc/pve`
cannot be read, a running dnsmasq goes on with the cards it knows, and none is started before the first reading. The journal
of the service names each of these reasons once when it begins, and says once when everything is there again.

**Nothing on this page is done by hand.** The role is converged on each host by the host itself:
the host tier's pull timer runs `ansible/relay-agent-host.yml` with a local connection from a
signed release tag (`docs/runbooks/relay-agent-host-pull.md`). The order, the human acts and the
secret names are in [relay-agent-automation.md](relay-agent-automation.md). The adopted executor
design answers owner act **OA1** for this role: Ansible runs on the host, never from a workstation.

## What the role does

`ansible/roles/relay_agent_vnet_dns` runs twice in a release. First in state `staged`, in the pull wrapper's phase `stage`,
before the dead-man timer of the outer table is armed: steps 1 to 6, all that needs a package mirror. Then in state
`present`, in each converge: steps 1 and 7 to 10. It downloads nothing, and stops when a package is not there.

1. installs a read-only check, `/usr/local/sbin/relay-agent-vnet-dns-check`. State `staged` looks first whether a mask or a
   unit file is at `/etc/systemd/system/dnsmasq.service` that this role did not write, and refuses: the rollback removes
   the mask, so the role takes over none;
2. asks apt only for the packages that the host does not have, and first with `apt-get install --simulate`. **A package that the
   host has is neither upgraded nor removed**, also not as a dependency. If apt would do that, or if its answer is not
   understood, the role names the package with both versions and installs nothing. The one exception is a version of
   `dnsmasq-base` that the release names ([Updates of dnsmasq](#updates-of-dnsmasq)). When nothing is missing, apt is not
   asked at all;
3. masks `dnsmasq.service`, then reads back that it is masked;
4. on a host that never had dnsmasq, requires that nothing listens on port 53 or 67;
5. in the mode `dnsmasq-only` alone: requires that apt's two timers are enabled, because they start the daily run. Then it writes
   the settings that limit `unattended-upgrades` to `dnsmasq` and `dnsmasq-base`, strict, with no automatic reboot. They come
   before the package, so it never runs without its limit, and a stage that is cut off before the install goes on the next time;
6. installs what is missing: `dnsmasq-base`, and in the mode `dnsmasq-only` also `unattended-upgrades`. apt gets each package that
   the simulation showed with its version, the dependencies too, so it fails where it would do something else by now. It is told
   again to remove nothing (`--no-remove`). The service notices a new program file and starts dnsmasq again.
   **A stage that is cut off while apt installs a package does not go on the next time.** dpkg then has a package half installed.
   Every later stage refuses and changes no package. Either it says which package it wanted and shows apt's line that ends with
   `not fully installed or removed`, or the install fails with apt's own line, `dpkg was interrupted`. `dpkg --audit`, as root, names
   the package and only reads. Nothing gets out of that by itself, and nobody types a command that apt or dpkg names. The
   way out is a reviewed change, and no hand step on the host;
7. writes the program `/usr/local/sbin/relay-agent-vnet-dns` and `/etc/relay-agent-vnet-dns/config.json` (the interface,
   the gateway, the range and the VMIDs);
8. writes `/etc/relay-agent-vnet-dns/dnsmasq.conf`, the whole configuration. A file that `dnsmasq --test` refuses never
   takes the place of the old one:

   | Directive | Why |
   | --- | --- |
   | `interface=<vnet>`, `except-interface=lo`, `except-interface=vmbr0`, `except-interface=vmbr0v2` | DHCP and DNS on this host's agent VNet and nowhere else, never on the LAN. The role refuses to act without the name, because dnsmasq with no `interface` line serves every interface |
   | `bind-dynamic` | Binds the addresses of that interface one by one. Never `bind-interfaces` beside it |
   | `dhcp-range=<net>,static,...`, `dhcp-hostsfile`, `dhcp-ignore=tag:!known` | A card the service has written down gets its address. Any other card gets no answer |
   | `dhcp-option=option:router`, `option:dns-server` | The VNet gateway, for both |
   | `stop-dns-rebind` | Drops an upstream answer that holds a private address |
   | `rebind-domain-ok=/chifor.me/` | The estate zone only: `relay`, `git` and `router` answer `192.168.2.51` on the LAN |
   | `bogus-priv` | Reverse lookups for private ranges are answered here, not forwarded |
   | `domain-needed` | A name with no dot is never forwarded |
   | `dns-forward-max=150` | The cap on queries in flight to the upstream resolver |
   | `log-dhcp` | Every DHCP exchange in the journal, with the MAC and the address |
   | `pid-file=/run/relay-agent-vnet-dns/dnsmasq.pid` | The one directory the unit lets it write in. Its default is read-only there, and dnsmasq ends when it cannot write the file |

   It sets no router-advertisement option and no IPv6 range;
9. writes `relay-agent-vnet-dns.service` and starts it, or restarts it when one of the files above changed. It is enabled
   at boot by a converge that did not load the outer table: while the table is on trial, neither unit is. The unit asks
   for `relay-agent-outer-filter.service` with `Requisite`: it starts after it, not without it, stops with it, and never
   starts it. The bridge may not exist yet, or have no address yet: the service waits for both;
10. runs the check. It fails the converge unless the default unit is masked and idle, this service is active (asked twice, a
   few seconds apart, because a program that ends at each start is active for a moment), ports 53 and
   67 are held by it on the agent VNet only (or by nothing while its bridge does not exist), the configuration is
   as above, no `dnsmasq@` unit runs and no SDN zone has `dhcp`.

| It never | Why |
| --- | --- |
| changes an interface, a bridge, a route, a firewall rule or `/etc/network` | Those are S20b, S20e and S21b |
| writes to `/etc/pve` | The service reads the VMs' configurations there, and the check reads `sdn/zones.cfg` |
| reboots a host or restarts a Proxmox service | No task does |

State `off`, the default, runs the settings check and nothing else.

## Updates of dnsmasq

`relay_agent_vnet_dns_unattended_mode` says how a security update reaches the host:

| Mode | What it does |
| --- | --- |
| `with-release`, the default | **Nothing on the host updates dnsmasq by itself.** The version of the first install stays until a host release names another one. `unattended-upgrades` is not installed, and no setting of apt is written |
| `dnsmasq-only` | Installs `unattended-upgrades` and turns on a daily run that updates `dnsmasq` and `dnsmasq-base` and nothing else. It never restarts the host |
| `host-policy` | The host has an `unattended-upgrades` with a policy of its own. The role changes nothing about it |

An update in the mode `with-release`:

1. **Somebody has to learn of it. Nothing of this estate says it yet.** Debian lists the security issues of the package at
   <https://security-tracker.debian.org/tracker/source-package/dnsmasq>. The page "Updates" of `ai-node3` in Proxmox's web
   interface shows a newer `dnsmasq-base`: Proxmox renews the package lists of each host once a day
   (`pve-daily-update.timer`). It sends a message about it only with an active subscription, or when the datacenter's
   setting `notify` has `package-updates=always` (pve-manager, `bin/pveupdate`).
2. A pull request sets the version in `ansible/host_vars/ai-node3.yml`, as Debian writes it and in quotes:

   ```yaml
   relay_agent_vnet_dns_version: "2.91-1+deb13u3"
   ```

3. The next signed host release brings it, as a network change with its notice. It takes `dnsmasq-base` to exactly this version.
   If the package mirror does not have it, if the installed one is newer, or if another package that the host has would change,
   the stage is refused: the installed dnsmasq goes on, the release is not applied, and each run of the timer tries again.
   Another version in a newer release ends that.

**There is no way back to an older version.** The line stays in the file until the next update.

**The change from `dnsmasq-only` to `with-release` needs the state `absent` first**, and `absent` is refused while the bridge exists
([Rollback](#rollback)). Until then the role refuses `with-release` on that host and removes nothing. The same holds for the change to
`host-policy`. From `with-release` to `dnsmasq-only` it is one line in `ansible/host_vars/ai-node3.yml`.

## What is where

| Thing | Where |
| --- | --- |
| The role | `ansible/roles/relay_agent_vnet_dns/` |
| The settings and their reasons | `ansible/roles/relay_agent_vnet_dns/defaults/main.yml` |
| The service's program | `ansible/roles/relay_agent_vnet_dns/files/relay-agent-vnet-dns.py` |
| dnsmasq's configuration, and the unit | `ansible/roles/relay_agent_vnet_dns/templates/` |
| The check | `ansible/roles/relay_agent_vnet_dns/files/relay-agent-vnet-dns-check.py` |
| The offline test | `scripts/tests/test_relay_agent_vnet_dns.py` (runs in the `script-tests` workflow) |
| The role lint | `.gitea/workflows/relay-agent-vnet-dns.yaml` |
| The play | `ansible/relay-agent-host.yml`, run on the host by its pull timer. There is no recipe: `just relay-agent-offline-check` reads files only |

## Decisions to record first

Record each one in the pull request that turns the role on. None is a secret.

| Variable | Decision | Default in the draft |
| --- | --- | --- |
| `relay_agent_host_vnet_dns_state` in `ansible/host_vars/ai-node3.yml` | `present`. The outer filter must be `present` too, or the play refuses | `off` |
| `relay_agent_vnet_dns_unattended_mode` | `with-release` or `dnsmasq-only`, and `host-policy` only from precondition 4 ([Updates of dnsmasq](#updates-of-dnsmasq)) | `with-release` |
| `relay_agent_vnet_dns_version` | Empty at the first install. Later the version of an update | empty |
| `relay_agent_vnet_dns_forward_max` | The forward cap | `150` |
| `relay_agent_vnet_dns_rebind_ok_domains` | Leave as is. The test pins it to the edge's zone | `chifor.me` |

The interface, the /24, the gateway, the range and the VMIDs are typed nowhere here. The play reads them from the host's
row of `kubernetes/infra/relay-agent-sdn/vnets.yaml` and from `kubernetes/infra/relay-agent-identity/identity.yaml`; a
test fails when a file of `host_vars`, `group_vars` or the inventory sets one. The other variables of this table may stand in
`host_vars`.

## Preconditions

Each of these is asserted on the host by the host tier's preflight (`ansible/relay-agent-host.yml`)
or by the role itself, and the run stops where one fails. The commands below define what each
assert reads. They are kept for reading a failed assert at a host's console; they are not steps to
run.

1. **The run is the host's own.** The role is converged from a signed release tag by the host's
   pull timer. A converge from a workstation is not part of this design.
2. **The pull request is green**: `script-tests` and `relay-agent-vnet-dns`. Offline, on any
   machine:

   ```bash
   bash scripts/relay-agent-offline-check.sh
   ```

3. **The host is as the plan measured it.** On each host:

   ```bash
   pveversion                                          # pve-manager/9.2.2
   dpkg-query -W -f='${Package} ${db:Status-Abbrev}\n' dnsmasq dnsmasq-base unattended-upgrades
   ss -H -lntup | grep -E ':(53|67)\s' ; echo "exit $?"   # no line, exit 1
   ls -l /etc/systemd/system/dnsmasq.service           # No such file or directory
   systemctl list-units --all 'dnsmasq*' 'systemd-resolved*' --no-legend
   ```

   Stop if anything listens on 53 or 67, if `dnsmasq` is already installed, or if a file or a link exists at
   `/etc/systemd/system/dnsmasq.service` before this role ran. The role would stop too; find out why first.
   `dnsmasq-base` already installed is fine.

4. **The install changes nothing that is there, and the update policy is known.** These lines read only. The answer is from the
   package lists as they are on the host; the role renews them and asks again:

   ```bash
   LC_ALL=C apt-get --simulate -o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache= -o Dir::Log::Planner= -o Dir::Log::Solver= install -y --no-install-recommends dnsmasq-base
   apt-config dump | grep -i -E 'Unattended-Upgrade|APT::Periodic'
   systemctl is-enabled apt-daily.timer apt-daily-upgrade.timer
   ```

   The simulation must list no `Remv` line, and no `Inst` line with a version in square brackets: that one is there and
   would change. Record every `Inst` line. With `dnsmasq-only` add `unattended-upgrades` to the first line. A package that is
   there already is left out of it, because apt upgrades what it is asked for and the role does not ask.

   If `unattended-upgrades` is already installed, read its policy: if it covers Debian security updates, set
   `relay_agent_vnet_dns_unattended_mode: host-policy` for that host; the role refuses the other two modes there. If it is
   not installed, `dnsmasq-only` installs it and turns on a daily `apt-get update` and a daily unattended run limited to the
   two dnsmasq packages. The two timers start that run, so the role refuses `dnsmasq-only` where one of them is not `enabled`, and
   turns on none itself. That is a change to how the hypervisors take updates, and `with-release` makes none: say in the
   pull request which one it is.

5. **The upstream resolver.** dnsmasq forwards to the resolvers in the host's `/etc/resolv.conf`.

   ```bash
   cat /etc/resolv.conf
   getent ahostsv4 relay.chifor.me                    # 192.168.2.51 on the LAN
   ```

   Record both. If `relay.chifor.me` does not resolve to `192.168.2.51` from the host, an agent VM
   would not reach the hub through this resolver either: stop and take it to the plan's S20d.

6. **A health baseline**, so that a fault that happens to fall in the window is not put down to
   this stage:

   ```bash
   pvecm status | grep -E 'Quorate|Total votes'       # Quorate: Yes
   systemctl --failed --no-legend
   df -h /mnt/pve/qnap-nfs                            # answers at once
   qm list | grep -E '400[123]'                       # this host's control plane: running
   ```

   And from outside the host, the control plane: `talosctl ... etcd status` shows 3 of 3 in sync
   (CLAUDE.md, "Talos / control-plane safety").

### Why there is no dead-man timer here

The plan asks for a local dead-man timer where an apply reloads host networking (S20b) or enables
the firewall (S21c). This stage does neither: it installs a package, writes files, masks one unit and runs one service that
can open sockets on the agent VNet's bridge only. It changes no interface, route or rule. It
needs no maintenance window under OA4. It still goes one host at a time, with the baseline above
read before and after.

## Apply

One host first. `ai-node3` is where the first agent VM will run, and the only host of the first
version.

What happens, in order, and what does it:

1. A pull request sets the host's switch, in `ansible/host_vars/ai-node3.yml` and nowhere else:

   ```yaml
   relay_agent_host_vnet_dns_state: present
   # relay_agent_vnet_dns_unattended_mode: host-policy   # only if precondition 4 says so
   ```

2. The owner creates a release tag. The signer in the cluster signs it, and the release workflow verifies the signature
   and pushes it as a tag ([relay-agent-automation.md](relay-agent-automation.md), "Host tier").
3. The host's pull wrapper verifies the tag. The settings of this role are part of the host's network
   inputs, so the wrapper first raises the ten-minute notice, the alert `HostNetworkChange`, and converges on a
   later timer run (`docs/runbooks/relay-agent-host-pull.md`, "The network-change protocol").
4. The outer table and the SDN guard converge first, then this role. If its last task, "Check the listeners and the
   configuration", fails, the host's run fails: the release is marked blocked on that host, its result metric says so, and
   a newer tag is needed. The task's output, in the journal of `relay-agent-host-pull`, names each failure.
5. The SDN apply makes the bridge later. The service sees it within seconds and starts dnsmasq; no second release is
   needed for that. The pull wrapper sees the bridge too and converges the applied release once more, and then the role's
   check runs with the VNet named.

### The hand steps this replaces

| Old step | What it did | Now owned by |
| --- | --- | --- |
| 1. Set the host's variables | An edit to `host_vars`, and three reads on the workstation | The pull request, and `scripts/tests/test_relay_agent_vnet_dns.py` in CI |
| 2. Dry run | The recipe with `--check --diff`, from the workstation | Nothing runs from a workstation. The wrapper's `plan` phase changes nothing and writes what the release wants of the host's network; the role's own simulation and refusals are what a dry run showed |
| 3. Apply | The recipe, from the workstation | The host's pull timer |
| 4. Read-back A | The reads of [Read-back A](#read-back-a-after-the-role-before-s20b) | The role's last task, on every run |
| 5. The other hosts | Steps 1 to 4 again, one host at a time | One pull request and one signed tag per host. Not in the first version |
| 6. Name the VNet after S20b | An edit and a second converge | The service waits for the bridge and starts by itself |

## Read-back

The role runs its check at the end of every converge and fails the host's run on any difference,
so nobody runs these to finish an apply. They define what the check reads, and they are the reads
for an incident at a host's console. The record of the stage is the result the R1 gate Job stores
(`kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml`); the relay repository's
`results/s20-readback.md` (`docs/plans/2026-12-25-vm-provider/results/`), which S20b's read-back
shares, links it.

### Read-back A: after the role, before S20b

```bash
systemctl is-enabled dnsmasq.service                   # masked
systemctl is-active dnsmasq.service                    # inactive
ls -l /etc/systemd/system/dnsmasq.service              # -> /dev/null
dpkg-query -W -f='${Package} ${Version} ${db:Status-Abbrev}\n' dnsmasq dnsmasq-base
ss -H -lntup | grep -E ':(53|67)\s' ; echo "exit $?"   # no line, exit 1
pgrep -a dnsmasq ; echo "exit $?"                      # no process, exit 1
systemctl is-active relay-agent-vnet-dns.service       # active: it waits for the bridge
journalctl -u relay-agent-vnet-dns -n 3 --no-pager     # "waiting for the bridge <vnet>"
/usr/local/sbin/relay-agent-vnet-dns-check --interface <vnet> ; echo "exit $?"
```

The check must end with `0 failed (no VNet named: nothing may listen on 53 or 67)` and exit 0.

Security updates, mode `with-release`: the role has set up no daily run, so there is nothing to read back but this:

```bash
dpkg-query -W unattended-upgrades                      # no packages found
ls /etc/apt/apt.conf.d/ | grep relay-agent-vnet-dns    # no line
```

Mode `dnsmasq-only`:

```bash
apt-config dump | grep -E 'Unattended-Upgrade::(Package-Whitelist|Automatic-Reboot)|APT::Periodic'
unattended-upgrade --dry-run --debug 2>&1 | grep -i -E 'whitelist|allowed origins|dnsmasq' | head -20
systemctl is-enabled apt-daily.timer apt-daily-upgrade.timer
```

Expect the whitelist with `^dnsmasq$` and `^dnsmasq-base$`, `Package-Whitelist-Strict "true"`,
`Automatic-Reboot "false"`, both `APT::Periodic` values `"1"`, and an allowed-origins line that
includes the Debian security archive. The dry run must not propose any package other than the two.

Then the baseline of precondition 6 again: quorate, no new failed unit, the NFS mount answering,
the control plane running.

### Read-back B: after S20b

```bash
systemctl is-active relay-agent-vnet-dns.service       # active
systemctl list-units --type=service --state=active --plain --no-legend 'dnsmasq@*.service'   # none
ss -H -lntup | grep -E ':(53|67)\s'
ip -br addr show dev <vnet>
/usr/local/sbin/relay-agent-vnet-dns show              # one line for each VM: its card and its address
/usr/local/sbin/relay-agent-vnet-dns-check --interface <vnet> --vnet <vnet> ; echo "exit $?"
```

This is the stage's success measure: ports 53 and 67 bound only on agent VNet addresses and never
on a bridge of the LAN. Read the `ss` lines against these shapes:

| Line | Reading |
| --- | --- |
| `udp ... <gateway>:53` and `tcp ... <gateway>:53`, process `dnsmasq` | Expected: DNS on the VNet gateway address |
| `udp ... 0.0.0.0%<vnet>:67`, process `dnsmasq` | Expected: DHCP bound to the VNet device. The address is a wildcard because a DHCP discover is a broadcast; `%<vnet>` is the binding |
| `[fe80::...]%<vnet>:53` | Accepted by the check, and expected to go once S20e sets `disable_ipv6` on the bridge. Record it |
| `0.0.0.0:67` with no `%<vnet>` | **Failure.** DHCP is open on every interface, those of the LAN included. Stop; see below |
| anything on a `192.168.2.x` address, `127.0.0.1`, `*`, `[::]`, `%vmbr0` or `%vmbr0v2` | **Failure.** Stop |

The check must end with `0 failed (VNets: <vnet>)` and exit 0.

If port 67 is an unscoped wildcard: stop. dnsmasq still answers only on `<vnet>`
(`interface=`, and the bridges of the LAN are excluded by name), and the outer table drops the rest, but the measure of this stage
is not met and the owner decides whether the two remaining layers are enough. Record the `ss`
output.

That the configuration is in effect, asked from the host itself (the proof from a guest is the R0 gate's rows):

```bash
dig +short @<gateway> relay.chifor.me                  # 192.168.2.51: rebind-domain-ok
dig @<gateway> -x 10.1.2.3 | grep status               # NXDOMAIN, answered here: bogus-priv
dig @<gateway> plainname | grep status                 # not forwarded: domain-needed
dig +short @<gateway> example.org                      # a public address: forwarding works
journalctl -u relay-agent-vnet-dns -n 30 --no-pager
```

If `dig` is not on the host, record that and leave these four to the gate's probe VM.

### Reading a lease

`log-dhcp` puts every exchange in the journal of the service. **In this draft that is the
host-local journal and nowhere else.** The plan says the lease lines are "shipped by the existing
journal shipper"; that shipper (`journal_ship`) does not run on the Proxmox hosts, and this draft
does not add it. The deviation, the retention read and the two ways to settle it are in
`docs/runbooks/relay-agent-outer-filter.md`, "Where the log lines are kept"; whatever is chosen
there holds for these lines too, with a matcher for `relay-agent-vnet-dns.service`. Until then
a lease is read on the host:

```bash
journalctl -u relay-agent-vnet-dns --no-pager | grep -E 'DHCP(DISCOVER|OFFER|REQUEST|ACK)'
```

A line carries the interface, the address and the MAC. The address says which VMID it was ([The address of a
VM](#the-address-of-a-vm)).

## Rollback

A pull request sets `relay_agent_host_vnet_dns_state: absent` for the host, and a signed host tag carries it
([relay-agent-automation.md](relay-agent-automation.md), "Teardown order"). **The role refuses while the VNet's bridge
exists**: a VM on it would have no DHCP and no DNS. So the SDN object is rolled back first (its own runbook). The role then
stops the service and removes its files, the mask it wrote, the check and its apt files, and nothing is on 53 or 67. On a
host where the role never ran it leaves a mask as it is. `dnsmasq-base` is left in place on purpose: it has no unit and no
listener. `unattended-upgrades` is removed only where this role installed it. What came with either package stays too, and
`apt autoremove` does not name it, because it counts as installed by hand. A later pull request
sets the state back to `off`, or removes the line.

**An emergency, a listener where it must not be.** This is the one act at a host's console that
this page keeps, because it must work with no network and no forge:

```bash
systemctl stop relay-agent-vnet-dns.service dnsmasq.service
ss -H -lntup | grep -E ':(53|67)\s' ; echo "exit $?"   # no line
```

This stops DHCP and DNS for agent VMs on that host. A running agent VM keeps its address until its
lease ends (one hour) and loses name resolution at once. Nothing else on the host uses dnsmasq. Then find the
cause, fix it in a pull request, and let the next signed tag start it again.

**Only the configuration is wrong.** Fix the template or the variable in a pull request; the next
converge writes the file and restarts the service.

## CI

- `script-tests` runs `scripts/tests/test_relay_agent_vnet_dns.py` on every pull request.
- `relay-agent-vnet-dns` runs yamllint, an Ansible syntax check and ansible-lint on the role. It
  has never run. Its three version pins are the ones `relay-agent-vm-image.yaml` uses and have no
  other source in this repository; ansible-lint was not available when the role was drafted, so
  expect to fix findings on the first run. It installs from PyPI and uses no credential.
- `just relay-agent-offline-check` runs the offline tests locally. No workflow converges a host.

## Not proved

Proved offline, with the committed service, the committed configuration, the committed outer table and dnsmasq 2.90 (Ubuntu's
package) in private Linux namespaces, 2026-12-26: dnsmasq listens on the bridge only (`<gateway>:53`, `0.0.0.0%<vnet>:67`);
two VMs get the addresses of their VMIDs; a VM that asks for the other one's address gets its own; an unknown card gets no
answer; a VMID with a new card gives that card the address; the bridge gone and back, and the outer table gone, stop and
start it. Two things differed there: the test could not change to the user `dnsmasq`, and `systemd` was not there.

Both were there on 2026-12-27, in a virtual machine with Debian 13, its own kernel and systemd 257, no network and Debian's
`dnsmasq-base` 2.91-1+deb13u2, converged by the role in the states `staged` and `present`:

- The package makes the user `dnsmasq` and brings no unit.
- The unit's hardening leaves dnsmasq what it needs. It runs as `dnsmasq`, holds the lease file that root opened for it, and
  was the same process after a minute. The guest got the address of its VMID, also after a new card and a restart of the unit,
  and the lease was in the file.
- A question from the network of `vmbr0` got no answer, also with port 67 on `0.0.0.0` without a device.

It is no Proxmox host: read-backs A and B still look at the user, the unit and the sockets there. Not measured: whether a
network reload on a host ever deletes the bridge and makes it anew, and how fast. The service handles that whether it sees
the bridge gone or not.

Each of these is an assumption of the draft. The step that settles it is named.

| Assumption | Settled by |
| --- | --- |
| A mask written as a symlink before the package exists keeps a later `dnsmasq.service` from starting | The role's own read-back and Read-back A |
| `/etc/pve` is there when the unit starts at boot (`pve-cluster.service`); if not, the service waits | The boot test of the R0 gate |
| In the mode `dnsmasq-only`: `unattended-upgrades` with the default Debian origins covers `dnsmasq-base` on a Proxmox host, and the strict whitelist keeps it from touching anything else | Read-back A: the dry run |
| The hosts have no `unattended-upgrades` today | Precondition 4 |
| The role behaves the same when the host runs it on itself with a local connection as it would over SSH | The first signed tag on `ai-node3` |

## Open

- **Two VMs with one card.** Neither gets an address, and the journal says so. That a VM sends only with the MAC address of
  its own card is for the VM's own firewall (`macfilter`), not for this service.
- **The upstream resolver is the host's own.** The configuration names no `server=`. If the owner wants
  agent DNS to go to a fixed resolver, that is one more line and a pin-table question (S20a).
