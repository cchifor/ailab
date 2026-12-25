# Runbook: dnsmasq on the Proxmox hosts for the agent VNets

Status: **DRAFT, nothing applied.** No command on this page has been run against the estate. The
listener check and the role's shape are tested offline (`scripts/tests/test_relay_agent_vnet_dns.py`).
What `apt`, `systemd`, dnsmasq and the Proxmox SDN plugin really do on the estate's Proxmox VE 9.2.2
is not, and [Not proved](#not-proved) lists every such point.

This is stage S20c of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A5 "Network and egress" and "DNS", and
section D). Agent VMs sit on a Proxmox SDN Simple zone with one VNet and one /24 per host. Guests
take their address over DHCP from PVE IPAM, and DHCP is served by dnsmasq on the host. The same
dnsmasq instance answers DNS on the VNet gateway address, and that address is the only resolver an
agent VM may use.

dnsmasq is not installed on the hosts today (operator, 2026-12-25 07:05Z). This stage installs it.
S20b (the SDN module) depends on it and comes after.

Every step here is an operator act. Nothing is run by an agent session. Where Ansible runs for this
apply is owner act **OA1** and is not decided: see [Preconditions](#preconditions), item 1.

## What the role does

`ansible/roles/relay_agent_vnet_dns`, state `present`, in this order:

1. installs a read-only check, `/usr/local/sbin/relay-agent-vnet-dns-check`;
2. refuses to go on if the install would remove a package (`apt-get install --simulate`);
3. **masks `dnsmasq.service`, then reads back that it is masked.** The Debian package starts that
   unit on install, and it listens on every interface, `vmbr0` included. The mask is a symlink to
   `/dev/null`, written before the package exists;
4. on a host that never had dnsmasq, requires that nothing listens on port 53 or 67;
5. installs the `dnsmasq` package. It never starts or enables any dnsmasq unit;
6. writes `/etc/dnsmasq.d/<zone>/50-relay-agent-vnet.conf`, the drop-in for the instance the SDN
   plugin will run as `dnsmasq@<zone>.service`:

   | Directive | Why |
   | --- | --- |
   | `stop-dns-rebind` | Drops an upstream answer that holds a private address |
   | `rebind-domain-ok=/chifor.me/` | The estate zone only: `relay`, `git` and `router` answer `192.168.0.51` on the LAN |
   | `bogus-priv` | Reverse lookups for private ranges are answered here, not forwarded |
   | `domain-needed` | A name with no dot is never forwarded |
   | `dns-forward-max=150` | The cap on queries in flight to the upstream resolver |
   | `log-dhcp` | Every DHCP exchange in the journal, with the MAC and the address |

   It sets no router-advertisement option and no IPv6 range;
7. restarts `dnsmasq@<zone>.service` only if it is already running and the drop-in changed;
8. keeps the package under security upgrades: installs `unattended-upgrades` limited to `dnsmasq`
   and `dnsmasq-base`, strict, with no automatic reboot (mode `dnsmasq-only`), or leaves a host's
   own policy alone (mode `host-policy`);
9. runs the check. It fails the converge unless the default unit is masked and idle, ports 53 and
   67 are held by dnsmasq on the named agent VNets only, the drop-in is in place, and the process
   that listens is the instance of **this host's zone** (`dnsmasq@<zone>.service`, read from the
   listener's control group), with no other `dnsmasq@` instance running and no other zone directory
   holding configuration without the drop-in.

| It never | Why |
| --- | --- |
| changes an interface, a bridge, a route, a firewall rule or `/etc/network` | Those are S20b, S20e and S21b |
| starts a dnsmasq instance | The SDN plugin does, when S20b applies |
| touches `/etc/pve` | The `absent` state reads `/etc/pve/sdn/zones.cfg`; nothing writes there |
| reboots a host or restarts a Proxmox service | No task does |

State `off`, the default, runs the settings check and nothing else.

## What is where

| Thing | Where |
| --- | --- |
| The role | `ansible/roles/relay_agent_vnet_dns/` |
| The settings and their reasons | `ansible/roles/relay_agent_vnet_dns/defaults/main.yml` |
| The drop-in | `ansible/roles/relay_agent_vnet_dns/templates/50-relay-agent-vnet.conf.j2` |
| The check | `ansible/roles/relay_agent_vnet_dns/files/relay-agent-vnet-dns-check.py` |
| The offline test | `scripts/tests/test_relay_agent_vnet_dns.py` (runs in the `script-tests` workflow) |
| The role lint | `.gitea/workflows/relay-agent-vnet-dns.yaml` |
| The recipe | `just relay-agent-vnet-dns` (`ansible/site.yml`, tag `relay_agent_vnet_dns`) |

## Decisions to record first

Record each one in the pull request that turns the role on. None is a secret.

| Variable | Decision | Who | Default in the draft |
| --- | --- | --- | --- |
| `relay_agent_vnet_dns_state` | `present` on a host, per host in `ansible/host_vars/` | Operator, after OA1 | `off` |
| `relay_agent_vnet_dns_zone` | The SDN zone id **of this host**, per host in `ansible/host_vars/`. Must be that host's `zone` in `kubernetes/infra/relay-agent-sdn/vnets.yaml` | Operator, with S20b | **none**: the role refuses to act without it |
| `relay_agent_vnet_dns_vnets` | The agent VNet interface on this host, once S20b has applied | Operator, after S20b | `[]` |
| `relay_agent_vnet_dns_unattended_mode` | `dnsmasq-only` or `host-policy`, from precondition 5 | Operator | `dnsmasq-only` |
| `relay_agent_vnet_dns_forward_max` | The forward cap | Operator | `150` |
| `relay_agent_vnet_dns_rebind_ok_domains` | Leave as is. The test pins it to the edge's zone | n/a | `chifor.me` |

The zone id differs per host (S20b creates one Simple zone per host, and refuses a shared one). Set
`relay_agent_vnet_dns_zone` in each host's `ansible/host_vars/<node>.yml` to that host's `zone` in
`kubernetes/infra/relay-agent-sdn/vnets.yaml`; after S20b has applied, `tofu output agent_vnets`
prints the same values. The VNet name differs per host too and goes in the same file. **Never put
either in a file the three hosts share** (`group_vars`, the `pve_nodes` vars of
`inventory/hosts.yml`): the drop-in would be written to `/etc/dnsmasq.d/<shared id>/` on every host,
while each host's real instance, `dnsmasq@<its own zone>`, reads only its own directory and would
run without `stop-dns-rebind`, `bogus-priv`, `domain-needed` and the forward cap. A resolver with no
rebind protection is a way round the egress rules. Two things hold this:
`scripts/tests/test_relay_agent_vnet_dns.py` fails the pull request if a host's value differs from
`vnets.yaml` or a shared file sets one, and the role's check fails on the host if the listeners are
not this zone's instance.

## Preconditions

All read-only. Host commands run as root on the host
(`python scripts/node-ssh.py <192.168.0.2|.3|.4> "<cmd>"`). Record the answers in the pull request.

1. **OA1 is answered** (plan section D). ailab's `justfile` runs Ansible from the workstation, and
   whether the workstation may run this apply was not established by the plan. Do not apply before
   the owner has said where host-setup applies run.
2. **Each host's zone id is fixed** in `kubernetes/infra/relay-agent-sdn/vnets.yaml` (S20b's pull
   request, which chooses all three rows) and copied to that host's `host_vars` as
   `relay_agent_vnet_dns_zone`. Three hosts, three different ids.
3. **The pull request is green**: `script-tests` and `relay-agent-vnet-dns`. On the workstation:

   ```bash
   python -m unittest discover -s scripts/tests -p "test_relay_agent_vnet_dns.py" -v
   ```

4. **The host is as the plan measured it.** On each host:

   ```bash
   pveversion                                          # pve-manager/9.2.2
   dpkg-query -W -f='${Package} ${db:Status-Abbrev}\n' dnsmasq dnsmasq-base unattended-upgrades
   ss -H -lntup | grep -E ':(53|67)\s' ; echo "exit $?"   # no line, exit 1
   ls -l /etc/systemd/system/dnsmasq.service           # No such file or directory
   ls -la /etc/dnsmasq.d 2>&1                          # absent, or empty
   systemctl list-units --all 'dnsmasq*' 'systemd-resolved*' --no-legend
   ```

   Stop if anything listens on 53 or 67, if `dnsmasq` is already installed, or if a file exists at
   `/etc/systemd/system/dnsmasq.service`. The role would stop too; find out why first.
   `dnsmasq-base` already installed is fine.

5. **The install removes nothing, and the upgrade policy is known.**

   ```bash
   apt-get update
   apt-get install --simulate --no-install-recommends dnsmasq unattended-upgrades
   apt-config dump | grep -i -E 'Unattended-Upgrade|APT::Periodic'
   systemctl is-enabled apt-daily.timer apt-daily-upgrade.timer
   ```

   The simulation must list no `Remv` line. Record every `Inst` line. If `unattended-upgrades` is
   already installed, read its policy: if it covers Debian security updates, set
   `relay_agent_vnet_dns_unattended_mode: host-policy` for that host; the role refuses
   `dnsmasq-only` there. If it is not installed, `dnsmasq-only` installs it and turns on a daily
   `apt-get update` and a daily unattended run limited to the two dnsmasq packages. That is a
   change to how the hypervisors take updates: say so in the pull request.

6. **The upstream resolver.** dnsmasq forwards to the resolvers in the host's `/etc/resolv.conf`.

   ```bash
   cat /etc/resolv.conf
   getent ahostsv4 relay.chifor.me                    # 192.168.0.51 on the LAN
   ```

   Record both. If `relay.chifor.me` does not resolve to `192.168.0.51` from the host, an agent VM
   would not reach the hub through this resolver either: stop and take it to the plan's S20d.

7. **A health baseline**, so that a fault that happens to fall in the window is not put down to
   this stage:

   ```bash
   pvecm status | grep -E 'Quorate|Total votes'       # Quorate: Yes
   systemctl --failed --no-legend
   df -h /mnt/pve/qnap-nfs                            # answers at once
   qm list | grep -E '400[123]'                       # this host's control plane: running
   ```

   And from the workstation, the control plane: `talosctl ... etcd status` shows 3 of 3 in sync
   (CLAUDE.md, "Talos / control-plane safety").

### Why there is no dead-man timer here

The plan asks for a local dead-man timer where an apply reloads host networking (S20b) or enables
the firewall (S21c). This stage does neither: it installs a package, writes two apt settings files
and one dnsmasq file, and creates a unit mask. It changes no interface, route or rule, and it starts
no service. The one way it could affect the host's network is the package's default unit binding
port 53 on every interface, and the role closes that before the install and fails if it happens. It
needs no maintenance window under OA4. It still goes one host at a time, with the baseline above
read before and after.

## Apply

One host first. `ai-node3` is where the first agent VM will run.

1. In `ansible/host_vars/ai-node3.yml`, and nowhere else:

   ```yaml
   relay_agent_vnet_dns_state: present
   relay_agent_vnet_dns_zone: <the `zone` of ai-node3 in kubernetes/infra/relay-agent-sdn/vnets.yaml>
   # relay_agent_vnet_dns_unattended_mode: host-policy   # only if precondition 5 says so
   ```

   The zone id differs per host: `ai-node1` and `ai-node2` get their own in step 5, each from its
   own row of `vnets.yaml`. Read-back before the dry run, on the workstation:

   ```bash
   python scripts/relay_agent_sdn.py subnets            # the zone and the VNet of each host
   grep -n relay_agent_vnet_dns_zone ansible/host_vars/ai-node*.yml ansible/group_vars/*.yml inventory/hosts.yml
   python -m unittest scripts.tests.test_relay_agent_vnet_dns.ZonePerHost -v
   ```

   The grep shows one line per host that has the role on, each with that host's own id, and no line
   from `group_vars` or the inventory.

2. Dry run, and read the diff:

   ```bash
   just relay-agent-vnet-dns --limit ai-node3 --check --diff
   ```

   Expect, on a first run: the check script, the mask, the package, the directory, the drop-in and
   the two apt files as changes; "Simulate the install" and "Refuse an install that removes a
   package" as ok. A failure in "Refuse to narrow an unattended-upgrades policy" means precondition
   5 was skipped.

3. Apply:

   ```bash
   just relay-agent-vnet-dns --limit ai-node3
   ```

   The play ends with "Check the listeners and the drop-in". If that task fails, its output names
   each failure; go to [Rollback](#rollback) if a listener is on port 53 or 67.

4. Do [Read-back A](#read-back-a-after-the-role-before-s20b) on `ai-node3`.

5. Repeat steps 1 to 4 for `ai-node1`, then `ai-node2`, one at a time, each after the read-back of
   the one before.

6. After S20b has applied on a host, set that host's VNet and converge again:

   ```yaml
   relay_agent_vnet_dns_vnets:
     - <the VNet interface of this host, from S20b>
   ```

   ```bash
   just relay-agent-vnet-dns --limit ai-node3
   ```

   Then do [Read-back B](#read-back-b-after-s20b). Until the VNet is named, a converge on a host
   whose zone is running **fails at the last task by design**: with no VNet named, any listener on
   53 or 67 is a failure.

## Read-back

Record the output of both parts, per host, in `results/s20-readback.md` in the relay repository
(`docs/plans/2026-12-25-vm-provider/results/`), which S20b's read-back shares.

### Read-back A: after the role, before S20b

```bash
systemctl is-enabled dnsmasq.service                   # masked
systemctl is-active dnsmasq.service                    # inactive
ls -l /etc/systemd/system/dnsmasq.service              # -> /dev/null
dpkg-query -W -f='${Package} ${Version} ${db:Status-Abbrev}\n' dnsmasq dnsmasq-base
ss -H -lntup | grep -E ':(53|67)\s' ; echo "exit $?"   # no line, exit 1
pgrep -a dnsmasq ; echo "exit $?"                      # no process, exit 1
cat /etc/dnsmasq.d/<zone>/50-relay-agent-vnet.conf
/usr/local/sbin/relay-agent-vnet-dns-check --zone <zone> ; echo "exit $?"
```

The check must end with `0 failed (no VNet named: nothing may listen on 53 or 67; zone <zone>)` and
exit 0. At this point nothing ties `<zone>` to an instance, because none runs yet: what holds the
value is the test against `vnets.yaml` (Apply, step 1). Read-back B is where the host proves it.

Security upgrades, mode `dnsmasq-only`:

```bash
apt-config dump | grep -E 'Unattended-Upgrade::(Package-Whitelist|Automatic-Reboot)|APT::Periodic'
unattended-upgrade --dry-run --debug 2>&1 | grep -i -E 'whitelist|allowed origins|dnsmasq' | head -20
systemctl is-enabled apt-daily.timer apt-daily-upgrade.timer
```

Expect the whitelist with `^dnsmasq$` and `^dnsmasq-base$`, `Package-Whitelist-Strict "true"`,
`Automatic-Reboot "false"`, both `APT::Periodic` values `"1"`, and an allowed-origins line that
includes the Debian security archive. The dry run must not propose any package other than the two.

Then the baseline of precondition 7 again: quorate, no new failed unit, the NFS mount answering,
the control plane running.

### Read-back B: after S20b

With `relay_agent_vnet_dns_vnets` set and the role converged again:

```bash
systemctl is-active dnsmasq@<zone>.service             # active
systemctl list-units --type=service --state=active --plain --no-legend 'dnsmasq@*.service'   # that one unit only
ss -H -lntup | grep -E ':(53|67)\s'
systemctl show -p MainPID --value dnsmasq@<zone>.service     # the pid in the `ss` lines above
cat /proc/$(systemctl show -p MainPID --value dnsmasq@<zone>.service)/cgroup   # ends with dnsmasq@<zone>.service
ip -br addr show dev <vnet>
/usr/local/sbin/relay-agent-vnet-dns-check --zone <zone> --vnet <vnet> ; echo "exit $?"
ls -la /etc/dnsmasq.d/ /etc/dnsmasq.d/<zone>/         # one zone directory, this host's, with the drop-in
```

`<zone>` is this host's own zone. The check fails with `is held by pid ... of dnsmasq@<other>.service`
if the listening instance is another zone's: then the drop-in is in a directory nobody reads, and
`relay_agent_vnet_dns_zone` in this host's `host_vars` is wrong. Fix the variable, converge, and
remove the directory that was written by mistake.

This is the stage's success measure: ports 53 and 67 bound only on agent VNet addresses and never
on `vmbr0`. Read the `ss` lines against these shapes:

| Line | Reading |
| --- | --- |
| `udp ... <gateway>:53` and `tcp ... <gateway>:53`, process `dnsmasq` | Expected: DNS on the VNet gateway address |
| `udp ... 0.0.0.0%<vnet>:67`, process `dnsmasq` | Expected: DHCP bound to the VNet device. The address is a wildcard because a DHCP discover is a broadcast; `%<vnet>` is the binding |
| `[fe80::...]%<vnet>:53` | Accepted by the check, and expected to go once S20e sets `disable_ipv6` on the bridge. Record it |
| `0.0.0.0:67` with no `%<vnet>` | **Failure.** DHCP is open on every interface, `vmbr0` included. Stop; see below |
| anything on a `192.168.0.x` address, `127.0.0.1`, `*`, `[::]` or `%vmbr0` | **Failure.** Stop |

The check must end with `0 failed (VNets: <vnet>; zone <zone>)` and exit 0.

If port 67 is an unscoped wildcard: do not go on to S20e. dnsmasq still answers only on interfaces
that have a `dhcp-range`, and S20e's input chain would drop the rest, but the measure of this stage
is not met and the owner decides whether the two remaining layers are enough. Record the `ss`
output and the files of `/etc/dnsmasq.d/<zone>/`.

That the drop-in is loaded, asked from the host itself (the proof from a guest is S20e's lease
check and S25a):

```bash
dig +short @<gateway> relay.chifor.me                  # 192.168.0.51: rebind-domain-ok
dig @<gateway> -x 10.1.2.3 | grep status               # NXDOMAIN, answered here: bogus-priv
dig @<gateway> plainname | grep status                 # not forwarded: domain-needed
dig +short @<gateway> example.org                      # a public address: forwarding works
journalctl -u dnsmasq@<zone>.service -n 30 --no-pager
```

If `dig` is not on the host, record that and leave these four to S20e's test VM.

### Reading a lease

`log-dhcp` puts every exchange in the journal of the instance. **In this draft that is the
host-local journal and nowhere else.** The plan says the lease lines are "shipped by the existing
journal shipper"; that shipper (`journal_ship`) does not run on the Proxmox hosts, and this draft
does not add it. The deviation, the retention read and the two ways to settle it are in
`docs/runbooks/relay-agent-outer-filter.md`, "Where the log lines are kept"; whatever is chosen
there holds for these lines too, with a matcher for the `dnsmasq@<zone>.service` units. Until then
a lease is read on the host:

```bash
journalctl -u dnsmasq@<zone>.service --no-pager | grep -E 'DHCP(DISCOVER|OFFER|REQUEST|ACK)'
```

A line carries the interface, the address and the MAC. It does not carry the VMID. Join it from
the MAC, which is in the VM's configuration and in PVE IPAM:

```bash
grep -il '<mac>' /etc/pve/qemu-server/*.conf
pvesh get /cluster/sdn/ipams/pve/status --output-format json
```

## Rollback

**Before S20b has applied on the host** (no zone, no instance):

1. In `host_vars`, set `relay_agent_vnet_dns_state: absent` for the host.
2. ```bash
   just relay-agent-vnet-dns --limit <host> --check --diff
   just relay-agent-vnet-dns --limit <host>
   ```
3. Read back:

   ```bash
   dpkg-query -W -f='${Package} ${db:Status-Abbrev}\n' dnsmasq unattended-upgrades 2>&1
   ls -l /etc/systemd/system/dnsmasq.service /etc/dnsmasq.d/<zone> /usr/local/sbin/relay-agent-vnet-dns-check 2>&1
   ls /etc/apt/apt.conf.d/ | grep relay-agent-vnet-dns ; echo "exit $?"
   ss -H -lntup | grep -E ':(53|67)\s' ; echo "exit $?"
   ```

   `dnsmasq` not installed; the three paths absent; no apt file of this role; nothing on 53 or 67.
   `dnsmasq-base` is left in place on purpose: it has no unit and no listener.
   `unattended-upgrades` is removed only where this role installed it.
4. Set the state back to `off`, or remove the line.

**After S20b has applied**, the role refuses `absent` while `dnsmasq@*` runs or a zone in
`/etc/pve/sdn/zones.cfg` has `dhcp dnsmasq`. Roll S20b back first (its own runbook), then do the
steps above. Removing dnsmasq under a live zone would leave the agent VNets with no DHCP and no DNS.

**An emergency, a listener where it must not be.** On the host:

```bash
systemctl stop dnsmasq.service 'dnsmasq@*.service'
ss -H -lntup | grep -E ':(53|67)\s' ; echo "exit $?"   # no line
```

This stops DHCP and DNS for agent VMs on that host. A running agent VM keeps its address until its
lease ends and loses name resolution at once. Nothing else on the host uses dnsmasq. Then find the
cause before starting anything again.

**Only the drop-in is wrong.** Fix the template or the variable and converge; the role restarts the
instance. To take the drop-in out by hand: move the file out of `/etc/dnsmasq.d/<zone>/` and
`systemctl restart dnsmasq@<zone>.service`. The next converge puts it back.

## CI

- `script-tests` runs `scripts/tests/test_relay_agent_vnet_dns.py` on every pull request.
- `relay-agent-vnet-dns` runs yamllint, an Ansible syntax check and ansible-lint on the role. It
  has never run. Its three version pins are the ones `relay-agent-vm-image.yaml` uses and have no
  other source in this repository; ansible-lint was not available when the role was drafted, so
  expect to fix findings on the first run. It installs from PyPI and uses no credential.

## Not proved

Each of these is an assumption of the draft. The step that settles it is named.

| Assumption | Settled by |
| --- | --- |
| The Proxmox plugin runs `dnsmasq@<zone>.service` and reads `/etc/dnsmasq.d/<zone>/*.conf`, so a `50-*.conf` file there is loaded | Read-back B: the `dig` answers, and the files of the directory |
| The plugin leaves a file it did not write in that directory when it regenerates its own (it is believed to remove only `10-*.conf`) | Read-back B after S20b's apply, and again after any later SDN apply: the check fails on a missing drop-in |
| The plugin accepts a zone directory that already exists | S20b's first apply |
| The `dnsmasq` package, not only `dnsmasq-base`, is what 9.2.2 needs (it ships `dnsmasq@.service`) | S20b's first apply: the instance starts |
| A mask written as a symlink before the package exists keeps `dnsmasq.service` from starting during the install | The role's own read-back and Read-back A |
| dnsmasq binds DHCP to the VNet device (`0.0.0.0%<vnet>:67`). It does when it serves exactly one interface; one VNet per host is that case | Read-back B |
| dnsmasq answers DNS on the gateway address at all on 9.2.2 (the plugin could set `port=0`) | Read-back B: the `dig` answers. If it does not, plan A5 "DNS" has no resolver and goes back to the owner |
| The plugin's `00-default.conf` sets `enable-ra`. With no IPv6 `dhcp-range` dnsmasq then advertises nothing; no option can switch it off from a drop-in | Read-back B: the check prints it as a note. The capture in S25b is the proof on the wire |
| `unattended-upgrades` with the default Debian origins covers `dnsmasq` on a Proxmox host, and the strict whitelist keeps it from touching anything else | Read-back A: the dry run |
| A security upgrade of `dnsmasq-base` is in effect without a restart | **It is not.** The package restarts only the default unit, which is masked. A running `dnsmasq@<zone>` keeps the old binary until it restarts. Open: see below |
| `log-dhcp` lines reach the host's journal | S20e's lease check: one lease, found with `journalctl -u dnsmasq@<zone>.service` on the host. They are not shipped ("Reading a lease") |
| A listener's unit is the last element of `/proc/<pid>/cgroup`, and the SDN plugin's instance is named `dnsmasq@<zone>.service` | Read-back B: the `cat /proc/.../cgroup` line. If the plugin names its unit differently on 9.2.2 the check fails closed, and the check is what changes |
| The plugin writes a `/etc/dnsmasq.d/<zone>/` directory only on the host of that zone. If it writes every zone's directory on every host, the check fails on the directories without the drop-in | Read-back B: `ls -la /etc/dnsmasq.d/`. Then the owner decides whether the role writes the drop-in into each, or the check reads only directories whose instance runs |
| The hosts have no `unattended-upgrades` today | Precondition 5 |

## Open

- **An upgraded dnsmasq is not restarted.** After an unattended upgrade the running instance still
  executes the old binary (`ls -l /proc/$(pgrep -o dnsmasq)/exe` shows `(deleted)`). The draft does
  not restart it by itself: a restart from an apt hook would run on every package operation of the
  host. Options for the owner: an alert on a deleted executable, or a restart by a small timer that
  compares the binary. Until then the operator restarts `dnsmasq@<zone>.service` after a dnsmasq
  security update.
- **The VMID is not in the lease line.** The plan words it as "each lease with its MAC and VMID in
  the journal". dnsmasq logs the MAC and the address; the VMID is one join away (above). Writing
  the VMID into the journal would need a `dhcp-script` on the host, which this draft does not add.
- **The upstream resolver is the host's own.** The drop-in names no `server=`. If the owner wants
  agent DNS to go to a fixed resolver, that is one more line and a pin-table question (S20a).
