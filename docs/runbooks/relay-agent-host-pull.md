# Runbook: a Proxmox host converges itself from a signed release tag

Status: **DRAFT, nothing applied.** No command on this page has been run against the estate. The
wrapper, the guard, the seed template and the manifest contract are tested offline
(`scripts/tests/test_relay_agent_host_pull.py`, `test_relay_agent_sdn_guard.py`,
`test_relay_agent_vm_build_seed.py`). What git, systemd, ifupdown2 and Proxmox VE 9.2.2 really do
on the hosts is not, and [Not proved](#not-proved) lists every such point.

This is the **host tier** of the VM-per-agent provider (relay issue 1051). Each Proxmox host pulls a
signed release tag of ailab from the public mirror, verifies it against the key this repository pins,
and runs the host roles on itself with a local connection. Nothing reaches into a host, and no root
credential for a host exists anywhere else. No Gitea Actions workflow applies anything.

The whole order of the three tiers, the human acts and the secret names are in
[relay-agent-automation.md](relay-agent-automation.md).

## The pieces

| Piece | File | On the host |
| --- | --- | --- |
| Pull wrapper | `ansible/roles/relay_agent_host_pull/files/relay-agent-host-pull.py` | `/usr/local/sbin/relay-agent-host-pull`, `relay-agent-host-pull.timer` |
| Manifest contract | `scripts/relay_agent_host_release.py` | `/usr/local/lib/relay-agent-host/relay_agent_host_release.py` |
| Host playbook | `ansible/relay-agent-host.yml` | run from the verified checkout, never installed |
| SDN guard | `ansible/roles/relay_agent_sdn_guard` | `/usr/local/sbin/relay-agent-sdn-guard`, `relay-agent-sdn-guard.path`, `relay-agent-sdn-guard.timer` |
| Build seed | `ansible/roles/relay_agent_vm_build_seed` | `<image storage>/snippets/relay-agent-vm-build-user-data-<release tag>.yaml`, one per release |
| Image inputs | `ansible/relay-agent-vm-image-inputs.yml` | read from the checkout |

Owned by the one-time owner bootstrap (`scripts/relay-agent-owner-bootstrap.sh host`), and **never
written by a role or by the wrapper** (a test pins this):

- `/etc/relay-agent-host/release.pub`: the public key releases are signed with (PEM, ECDSA P-256);
- `/etc/relay-agent-host/source.json`: `{"mirror_url": "https://...", "tag_pattern": "<regex>"}`.

Both must be root's and not writable by group or others, or the wrapper refuses. A release can
therefore change everything about a host except who signs releases and where they come from.

The key is **pinned in this repository**, `docs/keys/relay-agent-host-release.pub`, by a reviewed pull
request. The bootstrap pins only that file, and the wrapper refuses every release while the host's copy
is not the key on the mirror's `main`. So a pull request that replaces or removes the key stops every
host from accepting the old one at once; the owner then runs the bootstrap's `host --replace-key`.

## What a release is

- A **release tag** is any tag whose name fully matches the host's pattern. The pattern has exactly
  one group, the sequence: decimal digits with no leading zero. A higher sequence is a newer release.
- The **manifest** is one line of canonical JSON:
  `{"commit":…,"sequence":…,"tag":…,"tree":…,"version":1}`.
- The **signature tag** is an annotated tag named `<release tag>.sig` on the same commit. Its message
  is JSON with exactly `manifest` and `signature` (base64 of the DER ECDSA signature over the
  manifest bytes, as OpenBao transit returns it for `sha2-256`).

The owner creates the release tag on `main`, after a check that the commit's own tests passed. The signer in the cluster
(`scripts/relay_agent_host_signer.py`, a CronJob of `kubernetes/apps/relay-agent-release`) builds the manifest, has OpenBao
transit sign it, and publishes the signature. The release workflow signs nothing: it rebuilds the manifest with
`scripts/relay_agent_host_release.py`, verifies that signature under the committed key and pushes the signature tag. A
signature says "a release tag on `main`", and not "tested". The whole way:
[relay-agent-automation.md](relay-agent-automation.md#the-release-signature).

## What a timer run does

`relay-agent-host-pull run`, every five minutes, as root, under a lock:

1. require the pinned key and `source.json`;
2. fetch the tags and `main` of the mirror into `/var/lib/relay-agent-host/repo` (mode 0700);
3. for each release tag, highest sequence first, **refuse** it unless all of these hold:
   - its sequence is higher than the last applied one (`/var/lib/relay-agent-host/applied.json`):
     never a downgrade, never the same tag twice;
   - `<tag>.sig` exists and is an annotated tag;
   - the manifest **rebuilt on the host** from the tag name, its commit, its tree and its sequence
     equals the manifest the signature tag names;
   - `openssl dgst -sha256 -verify /etc/relay-agent-host/release.pub` accepts the signature;
   - that key is the one `main` pins at `docs/keys/relay-agent-host-release.pub`;
   - the commit is an ancestor of the mirror's `main`, and a descendant of the last applied commit;
   - it holds no file that Ansible loads only because of where it lies: a directory beside the playbook other than
     `roles`, `group_vars`, `host_vars` and `secrets` (Ansible runs the plugins and modules in it as root), another file of
     variables for this host than `ansible/group_vars/all.yml` and `ansible/host_vars/<hostname>.yml`, anything in
     `inventory/` but `hosts.yml`, or an `ansible.cfg` at the top. No play names such a file, so nobody who reads the play
     sees it. The journal names it, a test is red in the pull request that adds it, and the owner bootstrap refuses the
     same checkout (`relay-agent-host-pull check-tree DIR`). A new group of the hosts in the inventory needs a line in the
     wrapper (`GROUPS`);
4. check the commit out, detached;
5. run the playbook with phase `plan`. It changes nothing and writes what this release wants of the
   host's network;
6. if the network inputs are those of the last applied release **and the host is as that release left it** (step 8): phase
   `stage` where the release needs it, phase `converge`, then record the tag as applied. A release that wants the outer
   filter is recorded only while its tables are in the kernel;
7. otherwise follow [the network-change protocol](#the-network-change-protocol);
8. when no newer release exists, **look at the host itself.** With the applied release, the wrapper
   recorded two live readings, taken after the converge: whether this host's VNet bridge exists,
   and whether the tables of the outer filter are loaded, all of them. If either reading differs now,
   the wrapper verifies the applied tag again (the same signature and manifest checks; the tag, its
   sequence and its commit must be the applied ones) and converges it again, through the same
   plan, notice, arm and health path. The journal says `LIVE INPUTS CHANGED`. When `nft` gives no answer, the
   run ends with `failed` and changes nothing: no answer is not "not loaded".

Step 8 is what makes the first SDN apply need no second release tag: the bridge appears, the next
timer run sees it, and the DNS role and the outer filter converge with the bridge present. It also
reloads a table that disappeared outside a release, for example after a dead-man timer fired. A
re-converge that ends red blocks the release like any other, and then a newer tag is needed. Until then every run ends with
`blocked`, also while the host looks as it was recorded.

A newer release on such a host is a network change too, also when its network inputs are the applied ones: its converge
would load the table or bind the DNS service, so it is announced and runs under the same timer and health check.

A release that is refused changes nothing on the host: no file, no rule, no record and no notice. Only
the result metric and the journal say that it was refused. A signature alone is not enough: a tag must also
be on `main`, that is, merged, and have a higher sequence.

### After a power cut

Nothing on a host is repaired by hand. The runs of the timer recognise what a power cut or a kill leaves, and say so in the
journal:

- **The clone** (`THE CLONE IS DAMAGED: <why>`). When git fails, the wrapper looks for a lock that a killed git left and runs
  `git fsck`. A damaged clone is removed, that run ends, and the next one fetches all of it again from the mirror. What it
  then runs passes every check of step 3, like any release. When the mirror does not answer, the clone stays.
- **`applied.json`** (`DAMAGED: …`). It is what keeps an older release out, so it is kept twice, the second time as
  `applied-copy.json`. One is on the disk before the other is touched, so one power cut damages one at most, and that one is
  written again from the other. With no good copy, which takes more than a power cut, the runs end with `error` and change
  nothing: that is never "nothing was applied". The metric of the applied sequence is then missing, not 0.
- **`state.json`** (`DAMAGED: …`, then `NOT FINISHED: …`). It can have held a change that was cut off, so the applied release is
  verified and converged again: with a notice, the timer and the health check where the release touches the network. A release
  that was blocked before is tried once more.
- **The files of a release.** They are flushed to the disk before the release is recorded as applied. A cut before that leaves
  the release unrecorded, and the next run converges it again. The same when the flush fails (`could not be flushed to the
  disk`): that run ends with `failed` and records nothing. A change of the network is then finished by the next run, under
  the same notice while that one still counts (the mark `unfinished` in `state.json`). The table is in the kernel already, so no
  timer is armed and nothing is loaded again. A disk that never flushes shows as `failed` in run after run. The file of the
  build seed is on the image storage, a file system of its own: its role flushes it, and when that fails the converge failed.
- **A change of the network that loads no table** (the DNS service, the SDN guard). It carries the mark `unfinished` from its
  converge on, and the next run finishes it in the same way. Another release that comes before that is announced as a
  change too, also with the inputs of the applied one or with every switch `off`: a part of the first change is on the host.

The playbook is always called as

    ansible-playbook --diff -i inventory/hosts.yml -l <hostname> -c local -e @/run/relay-agent-host/run-vars.json ansible/relay-agent-host.yml

from the checkout. It refuses any other connection, any other host, and a caller that sets no phase.
Nothing else runs it: no workflow, no recipe and nobody over SSH. The files a host gets are changed by a
pull request and a release tag, never by hand on the host.

## The network-change protocol

A release changes the host's network when the hash of its network inputs differs from the applied
one. The inputs are: the three network switches, the zone, the VNet and the address range of this host in
`vnets.yaml`, the VMIDs, the hash of the rendered outer table and [its drill](relay-agent-outer-filter.md),
the dnsmasq settings, the guard's window, every file of the three network roles that are not `off`
(programs, templates, units, tasks; not their tests), and the dead-man script that the guard's role installs from
`scripts/`. So a changed program is announced like a changed address, also when it would change nothing: a notice too many is
the cheaper mistake. A release with unchanged inputs changes the network too when the host moved since the last apply
(step 8).

1. **Notice.** The wrapper raises the Prometheus alert **`HostNetworkChange`** (severity `info`, phase
   `before`) and records the time. Nothing else happens in that run. The alert carries a `change_id`
   (`ai-node3-v12-20261226T0100Z`: host, release number, minute) and the earliest start of the change,
   and reaches the owner's phone through the existing receiver `ntfy`. How it gets there:
   - the wrapper writes the metric `relay_agent_host_network_change_timestamp_seconds` into
     node_exporter's textfile directory. It knows no address and holds no credential for it;
   - it then reads this host's own node_exporter. While that does not serve the metric, the notice does
     not count: the run fails, and the next one starts over;
   - `kubernetes/apps/infrastructure/monitoring/host-network-change-rules.yaml` makes the alert. The
     route and the exception from `InfoInhibitor` are in `kube-prometheus-stack.yaml`, the only info
     alert that is delivered.
2. **Wait.** A later timer run goes on only when the notice is at least
   `relay_agent_host_notice_minutes` **and three minutes** old: an alert can take half that time to be
   delivered. The wrapper enforces a floor of ten minutes itself; a release can ask for more, not less.
   A notice older than an hour is raised again, under a new change id. A newer release with other network inputs gets a
   notice of its own too. A new notice replaces the one before it, which then ends without a report of its own (point 7). When
   the time has come the wrapper reads the nftables rule set of the host and logs it (`RULE SET before`), and the hash of
   `/etc/network/interfaces`; if it cannot read one of them, nothing is changed.
3. **Stage, then arm.** The `stage` phase brings everything that comes from outside the host: the packages of the DNS
   service, and the outer filter's tool with its list of VNets when one of the two is missing on the host or empty. It
   loads no rule and runs no service. When it fails, a package mirror that does not answer for example, the run ends with
   nothing armed and nothing loaded, and the next run tries again. Then, if the outer table has to be loaded or changed,
   `relay-agent-outer-filter deadman arm`. From here until the timer is cancelled nothing is downloaded: those ten minutes
   are the trial's.
4. **Converge.** The role loads the table (it refuses to load unarmed) and leaves the unit disabled
   at boot. The SDN guard and then dnsmasq converge in the same run. Then the rule set is read again and
   logged with its difference (`RULE SET after`, `RULE SET DIFFERENCE`); unreadable, the change is red.
5. **Health check**, local: corosync quorate, the default gateway answers, each storage mount
   answers, pveproxy answers on 127.0.0.1, this host's control-plane VM runs,
   `/etc/network/interfaces` has the hash it had before. Three consecutive good readings are needed. Settling and all
   rounds together may take 300 seconds; the wrapper and its role refuse settings that allow more, because the ten minutes
   of the timer also hold the converge.
6. **Green:** `deadman cancel`, converge again (the unit is enabled at boot), record the tag as
   applied. When this second converge fails or is cut off, the next run finishes the change (`NOT FINISHED` in the
   journal), under the same notice while the tables are still loaded. When that fails too, the release is marked blocked, and
   the tables stay loaded. **Red, or a first converge that failed:** the timer is not cancelled. It fires and
   removes the table. `applied.json` stays as it was, and the release is marked blocked: it is not tried again.
   A newer release tag is needed. Fifteen minutes later the rule set the host is left with is logged
   once (`RULE SET left`).
7. **Report.** The same alert is raised with phase `after`, the same `change_id` and an outcome, for 30
   minutes: `applied`, `failed` (red, a converge that failed, or a host's first release that was cut off and whose tag is
   gone), or `withdrawn` when an announced change never began and will not run any more (its tag is gone, or a newer release
   changes no network). When a run is cut off before its report, the next one makes it: the alert of phase `before` has no end
   of its own. **A notice that another one replaces ends without a report of its own:** when the next run has another change to
   announce, whether the first one ran or not. The journal has it: both `NOTICE` lines, and between them how the first change
   ended, if it came to an end (`APPLIED`, `NETWORK STEP FAILED` or `result failed`).

**A pull that is killed after the table was loaded and before the timer was cancelled** (the host reboots, somebody ends
the unit) ends like a red one: the next run marks the release blocked, the timer fires and removes the table (after a
reboot neither is there), and a newer release tag is needed. The host stays reachable all the time. **A VNet that exists already then has no filter for about two
minutes**, until the guard has read the missing table twice and stops every VM on it
([relay-agent-vm-deadline-stop.md](relay-agent-vm-deadline-stop.md)); what starts one is stopped again. DHCP and DNS of the
VNet end with the table. In those two minutes a VM that runs reaches the host's own ports, and can send to any address the
host has a route to; a new connection to the LAN gets no answer, because the table is also what translates its address.
Taking the VNet itself down until the table is
back is not done: the bridge is Proxmox's, and putting it up again would be a second program that changes the network.

What the host cannot see is whether the alert was delivered: Prometheus, Alertmanager and ntfy may be
down. That is `AlertmanagerFailedToSendAlerts` and the watch over the monitoring itself, not this wrapper.

The health inputs are `relay_agent_host_pull_health_control_plane_vmid` and
`relay_agent_host_pull_health_storage_paths` in the host's host_vars. While either is null the
health check is red, so no network change is made on that host.

## The SDN guard

The in-cluster applier applies the SDN workspace through the Proxmox API, and Proxmox then reloads
networking on every host. The guard replaces arming `relay-agent-sdn-deadman.sh` by hand:

- while the host is healthy and nothing is staged it keeps a last-known-good copy of
  `/etc/network/interfaces.d/sdn` and `/etc/network/interfaces`, and gives the dead-man script its own copies of the two in
  `/var/lib/relay-agent-sdn-deadman`, so that a restore needs no room on the disk. Copies that could not be written then are
  written by the next `status`, and the host is **not ready** while that fails. While a person's own dead-man timer is armed
  nothing writes them, and they are no reason: that timer restores what it was armed with. When systemd does not say whether one
  is armed, nothing writes them either, and the host is not ready;
- `relay-agent-sdn-guard.path` starts a watch when the SDN file changes. Three good health readings
  inside the window (180 s) make the new files the last-known-good. A window that ends red hands
  the last-known-good to the dead-man script and runs its `fire`, which restores both files and
  runs `ifreload -a`. The window is seconds: a reading that hangs is cut off when it ends. An SDN file
  that changes during a watch of the main file makes it the watch of an SDN apply, and a watch that
  fails after an SDN change restores;
- `relay-agent-sdn-guard.timer` starts the same watch ten minutes after boot and every ten minutes, for
  a change that no file event told of, and for a watch or a restore that a power loss ended. When the loss
  came while the last-known-good was being replaced, the one from before counts again and the new files are
  judged once more. The watch ends at once when nothing changed. A restore whose `ifreload -a` failed is
  made again while the health is red;
- it compares the host's **packet-filter rules and forwarding switches** with its reading from before
  the apply (below);
- it reports **not ready** while `/etc/network/interfaces.new` exists, because the apply's reload
  would activate that file;
- on a host whose row of `vnets.yaml` has `apply: true`, it reports **not ready** while the outer
  table `inet relay_agent_outer` is not loaded: a VNet is never applied on a host whose filter is
  not in the kernel. The playbook derives that requirement from the row; it is not a host variable,
  and it refuses an `apply: true` row on a host whose outer filter or guard is switched off;
- on the same host it reports **not ready** while the edge proxy does not know the host's address as an agent's. An agent
  VM leaves the host with the host's address, so the guard asks the edge itself: `relay` must be served, and the first
  other name of `kubernetes/edge/lan-hosts.json` must be refused with 403. So no SDN plan is announced before the change
  of `docs/runbooks/relay-agent-vm-edge-tier.md` is live, and none while it is taken back;
- `relay_agent_sdn_guard_ready` (node_exporter textfile) is what the in-cluster notice reads before
  an SDN plan is announced: it refuses to announce unless every host of the inventory reports
  ready. The pull wrapper refreshes it on every timer run.

A change to `/etc/network/interfaces` alone is somebody's own edit: the guard adopts it when the
host is healthy and never undoes it.

### What an SDN apply may change, and what it may not

Proxmox's SDN can write packet-filter rules of its own when it brings a VNet up. With `snat` on, it
writes two (`pve-network`, `SimplePlugin.pm`): the translation of the `/24`, and

    iptables -t raw -I PREROUTING -i fwbr+ -j CT --zone 1

which puts the traffic of **every** firewall-flagged guest of the host, a control plane included,
into another conntrack zone. That rule is prevented first and judged second:

- **Prevented.** The SDN module keeps `snat = false`, so Proxmox writes neither rule. The outer table
  translates each agent `/24`, and gives a conntrack zone to the firewall bridges of agent VMIDs only
  (`scripts/relay_agent_outer_filter.py`, `NETWORK_CHAINS`).
- **Judged.** While the network files are the last-known-good, the guard keeps a reading of every
  nftables rule (the outer table's too), every `iptables-save` and `ip6tables-save` rule, every
  forwarding switch and the `bridge-nf-call` switches: `/var/lib/relay-agent-sdn-guard/rules.json`.
  Each run of the pull timer takes it again and logs what moved since. In a watch the guard reads again
  and allows two differences, both of this host's own VNet: `net.ipv4.conf.<vnet>.forwarding` is 1 now, and
  so is `net.ipv6.conf.<vnet>.forwarding`. An apply that turns the first off, or brings the VNet up without it, is
  undone: the agent VMs would have no way out. The second comes with the first: `ifupdown2` turns both on for every
  bridge with an address. It is allowed only while `net.ipv6.conf.all.forwarding` reads 0 after the apply, because the
  kernel forwards IPv6 only when that one is 1. With 1 there the apply is undone, and so is a later one that turns the
  VNet's IPv6 switch off, or an apply that turns on the switch of another interface. Counters,
  the chains of `pve-firewall` and the jumps to them, empty chains whose policy is accept, and the interfaces
  of a guest that started or stopped are not compared. Anything else is red, a rule that went or moved as
  much as one that came. `nft`, `iptables-save` and `ip6tables-save` have to be on every host that has
  the guard: without one of them the host is not ready.

A difference on three consecutive readings undoes the apply at once; it does not wait for the end of
the window. After `ifreload -a` the guard reads again. If one of the two rules above was added and is
still there, it deletes that rule. It writes a moved switch back to its old value. It deletes no other
rule. What is left is written to `rules-changed.json`, logged as `STILL DIFFERENT`, and exported as
`relay_agent_sdn_guard_rules_changed`; the host stays not ready, so no SDN plan is announced, until
the difference is gone. `RelayAgentSdnApplyUndone` and `RelayAgentSdnRulesChanged` are the alerts.

A rule that somebody else changes during the 180 seconds undoes the apply too. That is the safe side:
the apply is made again, in a new window.

## The build seed

`relay_agent_vm_build_seed` writes the cloud-init user-data of the image build VM as a snippet on
the image storage. The file holds no secret. It installs git and ansible-core, writes an inventory
whose only group is `relay_agent_vm_image`, embeds `scripts/relay-agent-vm-build-guest.sh` from the
verified checkout, and starts it as a transient systemd unit, so that the image role's purge of
cloud-init cannot end the build. The wrapper receives, in `/etc/relay-agent-vm-build/build.env`:

    RELAY_AGENT_BUILD_AILAB_URL      the mirror URL this host verified the release from
    RELAY_AGENT_BUILD_AILAB_COMMIT   the exact commit of the verified release
    RELAY_AGENT_BUILD_INPUTS         ansible/relay-agent-vm-image-inputs.yml (inside the checkout)

**One file per release**, named with the release's tag and never overwritten by another release. The build VM reads its
file when it starts, which can be hours after its plan was made: a release that converges in between leaves it alone. The
template workspace names the file of the release in `host-facts.yaml`. Files of earlier releases stay until the role is
`absent`, which removes them all.

The role refuses while `ansible/relay-agent-vm-image-inputs.yml` holds a null (no relay release is pinned), and while the image
storage is not named in the host's host_vars. It adds the `snippets` and `import` content types to
that storage only when `relay_agent_vm_build_seed_manage_content` is true.

## Switching a host on, and off

Everything is a pull request to `ansible/host_vars/<node>.yml`, followed by a release tag. All
three hosts carry the block. `ai-node1` and `ai-node2` have the SDN guard alone, and they need it
before any VNet is applied anywhere, because an SDN apply reloads networking on every host.
`scripts/tests/test_relay_agent_sdn_guard.py` refuses a `vnets.yaml` with an `apply: true` row
while a host of the inventory has the guard off.

| Variable | Values |
| --- | --- |
| `relay_agent_host_vnet_dns_state` | `off`, `present`, `absent` |
| `relay_agent_host_outer_filter_state` | `off`, `present`, `absent` |
| `relay_agent_host_sdn_guard_state` | `off`, `present`, `absent` |
| `relay_agent_host_build_seed_state` | `off`, `present`, `absent` |
| `relay_agent_host_deadline_stop_enabled` | `true`, `false`. In every host's file it follows the outer filter's state, and the play refuses `false` beside `present` |

The zone and the VNet are never written in host_vars: the playbook reads this host's row of
`kubernetes/infra/relay-agent-sdn/vnets.yaml`, and passes the VNet to the roles only when its bridge
exists on the host.

Teardown is the same path with `absent` (the deadline stop follows the outer filter). The playbook then runs the
roles in the order deadline stop, DNS, outer filter, seed, guard. **The VNet goes first**, by the SDN module: while this
host's bridge exists, the play refuses in its `plan` phase, before any role, a release that takes the outer filter, the DNS
service, the SDN guard or the deadline stop away. The next run goes on by itself once the VNet is gone. The converge asks the
same again: a VNet that came between the two is refused there, before any role too, and then the release is blocked like after
any failed change of the network, and a newer tag is needed. Removing the timer and the pinned key is the owner bootstrap's
`teardown`.

The guard's role first stops what starts a watch, and then waits for a watch, a restore or an operator's own dead-man timer that
is still running. It stops none of the three. When the wait ends in vain, at the latest with the 1800 s that the pull wrapper gives a
converge, the converge fails and no file of the guard was removed. What starts a watch stays stopped, so the host reports not
ready, and the release is blocked like after any failed change of the network: when the run is over a newer tag is needed.

## Reading a host

- `journalctl -u relay-agent-host-pull` shows every run: `VERIFIED`, `REFUSED <tag>: <why>`,
  `NOTICE`, `REPORT`, `APPLIED`, the result, what the playbook changed in every file (`--diff`), and the
  rule sets: `RULE SET before`, `RULE SET after`, `RULE SET DIFFERENCE`. A converge that is no network
  change logs the whole sets only when they differ. `pve-firewall` writes rules of its own at any time, so
  a difference can hold a guest that started meanwhile.
- `relay-agent-host-pull status` prints `applied.json` and `state.json`. The mark `unfinished` in the second says that the
  next run converges once more.
- `relay_agent_host_pull_applied_sequence`, `relay_agent_host_pull_last_result{result=…}` and
  `relay_agent_host_pull_sdn_guard_state` are in node_exporter's textfile directory, and so is
  `relay_agent_host_network_change_timestamp_seconds{change_id=…,phase=…,outcome=…}`, the notice. On the
  node with the agents' store also `relay_agent_host_pull_orphan_volumes`: the disks that no VM names
  ([relay-agent-bootstrap.md](relay-agent-bootstrap.md), "The store").
- `relay-agent-sdn-guard status` says ready or not, and why. It changes nothing of the host's network. It does write files of
  its own: the reading of the rules, and the dead-man script's copies where they are not the last-known-good.
- The alert `RelayAgentHostPullNotCurrent` (a warning on the operators' stream) comes when no run ended `applied` or `current` for
  26 hours, when none ran for 26 hours, or when the result has been missing for an hour. It is silent on a host that never had the
  program. The teardown of the owner bootstrap removes `relay_agent_host_pull.prom` and the notice's file from node_exporter's textfile
  directory. The alert then comes once, about an hour later, because the result is missing, and ends by itself 25 hours after the file
  was removed; who wants quiet before that sets a silence for this alert and this host.

## What still needs a person

- Run the owner bootstrap once on each host as root, and compare the printed key fingerprint.
- Create each release tag.
- Merge the pull requests that record decisions: the host switches, the image inputs. The storage
  mount point of the health check is recorded (the QNAP share, ADR 0043), and the playbook reads the
  image storage id from
  `kubernetes/infra/relay-agent-identity/identity.yaml`.
- After a blocked release: read the journal, fix the cause in Git, and create a newer tag.

Not a person's any more: a second release tag after the first SDN apply (step 8 of the timer run).

## CI

`.gitea/workflows/relay-agent-host-tier.yaml` runs yamllint, the syntax checks, ansible-lint and
the three offline tests. It holds no credential and applies nothing. Before merging, confirm its
three pins. The job fails when a test did not run.

## Not proved

1. **The re-converge on a live change** (step 8) has only run in the offline test, with a scratch
   `/sys/class/net` and a stand-in `nft`. That the bridge of a Proxmox VNet shows up under
   `/sys/class/net/<vnet>` and that `nft list table` answers for the outer filter's tables as the wrapper
   expects is unproved on Proxmox VE 9.2.2.
2. `PathChanged=` on `/etc/network/interfaces.d/sdn` firing for the way Proxmox writes that file.
   The unit also watches the directory for that reason. Unproved on Proxmox VE 9.2.2.
3. That `/usr/bin/ansible-playbook`, `/usr/bin/git` and `/usr/bin/openssl` exist on the hosts. The
   role fails without them; the owner bootstrap has to install `ansible-core` and `git`.
4. `pvecm status`, `qm status` and the pveproxy probe as health readings during an `ifreload`; that
   node_exporter answers on `127.0.0.1:9100` (the role `node_exporter` lets it listen on every address).
5. `pvesh get /storage/<id>` returning `path` and `content` for a directory storage, and
   `pvesm set --content` accepting `import` on Proxmox VE 9.2.2.
6. A release that was **blocked** is not tried again by step 8: a red health check needs a cause
   fixed in Git and a newer tag. Step 8 re-converges the applied release only.
7. A red health check after a change that had no dead-man timer (dnsmasq, the SDN guard) undoes
   nothing. The release is blocked and the journal says why.
8. The roles of `ansible/site.yml` (the host baseline, `pve_base` and the rest) are not part of the
   pull playbook. Moving them is a separate decision. The relay-agent host roles are no longer in
   `ansible/site.yml`: this playbook is the only place that names them.
