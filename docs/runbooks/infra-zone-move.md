# Runbook: C2, moving the lab's infrastructure to the Infra VLAN

C2 moves the hypervisors, the Talos nodes, the registry, the model servers and the operator VM from Home
(`192.168.0.N`, untagged) to the `Infra` zone (VLAN 2, `192.168.2.N`, same host number). The network side
(the zone, its rules, the transition pairs, the switch ports) belongs to the networking change. This runbook
covers the host side: what is done before anything moves, how one ai-node's **bundle** (the hypervisor, its
control plane and its agent node) moves, and how to recover when a step fails.

Why bundles: each Talos node reaches the QNAP storage service (`10.55.0.254`, all iSCSI, most NFS PVs and
Trident's API) through `10.55.0.254/32 via <its own hypervisor>`, which must be on-link, and the hypervisor
SNATs only the VM subnets it is told about (`ansible/roles/storage_router`). A node and its host therefore
change subnet in the same sitting.

Why leave-and-rejoin: Talos v1.14.2 never updates a stored etcd peer URL. `internal/app/machined/pkg/system/
services/etcd.go` starts a member that has data with `initial-cluster-state existing` and calls no
MemberUpdate. A plain re-IP keeps the old URL, and after the second CP moves, two members dial each other at
dead addresses. Each CP therefore leaves etcd, has EPHEMERAL (`/var`, including etcd's data) wiped, boots on its new
address from a staged config and joins again as a learner. The join removes a member of the same name first
(`addMember`). Promotion is retried for **10 minutes only**: a learner left after that stays a learner
until rung i below.

## Rules for the whole move

- **Never end a sitting below etcd 3/3.** A stop is allowed only before a host's network change (H), or after its
  CP has rejoined and passed verification. If any rung past i of the recovery ladder was needed, the next
  bundle does not start that day.
- **tofu freeze**: no `tofu plan`/`apply` on `kubernetes/infra` or `kubernetes/infra/agent-nodes` while the
  cluster is mixed, until the per-node values of every moved node (this module's `control_planes[*]` and
  `agent_nodes[*]` fields `vlan_id`, `gateway`, `network_prefix`, `vip`, `edge_vip`, `net_zone`, the new `ip`
  and `host_ip`) are merged and the first plan has been read. Put a `STATE-FROZEN-C2.txt` beside each state copy.
  The first CP plan after #2937 (read 2026-12-30 at the defaults, -refresh=false) is: the three pending cp
  config updates, `terraform_data.cluster_endpoint` created, and `talos_cluster_kubeconfig.this` plus
  `local_sensitive_file.kubeconfig` replaced (the create triggers `replace_triggered_by` once: a fresh admin
  kubeconfig from cp1, fetched before the old one is dropped, `create_before_destroy`). No VM. Copy
  `_out/kubeconfig` aside before that apply.
  The moves themselves are `talosctl patch` (staged) and `qm set`: the talos provider's `apply_mode` is
  `no_reboot`, and a move needs `staged`.
- **Every agent-nodes apply in C2 is `-target`ed**, and its plan read first. On 2026-12-30 the module carries relay's own
  `talos_machine_configuration_apply.relay_worker["relay-worker-1"]` drift since the 12-08 apply (the pool's v1.15.0
  install image, 06eadedeb): an untargeted apply would push it. The relay-worker power change (`started`/`on_boot`)
  is `-target='proxmox_virtual_environment_vm.relay_worker["relay-worker-1"]'`. The states for C2 are the copies on
  dev-operator, `~/tofu-state-c2-20261230/` (mode 600); the workstation's stay as they were.
- Every `talosctl` call names its endpoint and node (`-e <ip> -n <ip>`): the talosconfig's endpoints go stale
  during the move. Use `kubernetes/infra/_out/talosctl-1142.exe` (v1.14.2), never the system v1.6.2.
- No controller or UniFi write while etcd is at 2/2.
- The owner says yes to each bundle immediately before it starts, naming its actions: drain cpN, stop
  agent-node-N, re-address ai-nodeN, reset cpN.

## Before any move: the additive changes (live, no reboot)

These are applied while every node is still on Home. They only add.

1. **This module's certSANs, the etcd ingress list and the zone labels**, one CP at a time, cp2 last. For each
   CP, check the etcd gate (below), then:

   ```bash
   T=kubernetes/infra/_out/talosctl-1142.exe; IP=192.168.0.41
   cat > c2-s02-cp.yaml <<'EOF'
   machine:
     nodeLabels:
       ailab.io/net-zone: home
     certSANs: ["192.168.0.40", "192.168.2.40", "192.168.0.41", "192.168.0.42", "192.168.0.43", "192.168.2.41", "192.168.2.42", "192.168.2.43"]
   cluster:
     apiServer:
       certSANs: ["192.168.0.40", "192.168.2.40", "192.168.0.41", "192.168.0.42", "192.168.0.43", "192.168.2.41", "192.168.2.42", "192.168.2.43"]
   ---
   apiVersion: v1alpha1
   kind: NetworkRuleConfig
   name: etcd-ingress
   portSelector:
     ports:
       - 2379-2380
       - 2383
     protocol: tcp
   ingress:
     - subnet: 192.168.0.41/32
     - subnet: 192.168.0.42/32
     - subnet: 192.168.0.43/32
     - subnet: 192.168.2.41/32
     - subnet: 192.168.2.42/32
     - subnet: 192.168.2.43/32
   EOF
   $T -e $IP -n $IP patch mc --mode=no-reboot -p @c2-s02-cp.yaml --dry-run
   ```

   The patch carries the whole rule document (what `controlplane.yaml.tftpl` renders with this module's
   `etcd_peer_extra_ips`), so the result is the same whether Talos merges the document or replaces it. The
   dry-run must show exactly the six /32s, each once, the ports unchanged, and no other change than the label
   and the certSANs. If a /32 shows twice (the list appended), stop and drop the three `192.168.0.4x` lines from
   the patch. Then apply it without `--dry-run`. Check:
   `get certsans k8s` lists `192.168.2.40`; `kubectl --context admin@ai get --raw /readyz` answers through the
   VIP; the kube-apiserver static pod on that CP restarted once; the etcd gate passes again.
2. **The agent nodes**: the label only (`machine.nodeLabels.ailab.io/net-zone: home`), `--mode=no-reboot`.
3. Verify every node: `kubectl --context admin@ai get nodes -L ailab.io/net-zone` shows `home` on all seven
   (relay-worker-1 excepted: it is not in this template). The MetalLB change that selects by the label
   merges only after this check.

## The etcd gate

From a CP that is not the target:

```bash
$T -e <other> -n 192.168.0.41,192.168.0.42,192.168.0.43 etcd status   # three rows, one leader (not the target), no errors, applied indexes equal
$T -e <other> -n <other> etcd members                                 # three members, LEARNER false on all
```

If the target leads: `$T -e <target> -n <target> etcd forfeit-leadership`. Take a snapshot, and copy it to two
failure domains other than the bundle's host, with sha256 on both sides. Use dev-operator plus a dev worker on
another host, or the in-cluster talos-backup job. Never take a snapshot onto the workstation as the only copy.

## H: a hypervisor's address move

No IaC holds a Proxmox host's `/etc/network/interfaces` or corosync. H is by hand, through
`scripts/node-ssh.py`, and `inventory/hosts.yml` follows in the bundle's PR. A host never holds a Home and an
Infra address at the same time. There is no BMC: a lockout is a walk to the box, so the owner stays at home and
reachable for the whole of H.

**Every step is one self-contained script, run in its own session.** Step 0 prints its directory
(`/root/c2-<host>-<HHMM>`); every later script names that directory LITERALLY in its first line, never through a
variable from an earlier session: step 1 drops the SSH session, and the peer of step 4 has no such directory at
all (its own copies go to a directory it names itself). Below, `$B` stands for that literal path.

### Step 0: checks and backups (nothing changes yet)

```bash
B=/root/c2-$(hostname)-$(date -u +%H%M); mkdir -p $B; echo "B=$B"   # note it: later steps write it out
test ! -e /etc/network/interfaces.new                   # MUST be absent: pvenetcommit applies it at the next boot
ifquery -a -c                                           # running state == config, exit 0
cat /sys/class/net/vmbr0/bridge/vlan_filtering          # 0: tag=N guests make PVE build <uplink>.N + vmbr0vN
cp -a /etc/network/interfaces /etc/hosts /etc/resolv.conf $B/
cp /etc/pve/corosync.conf $B/corosync.conf
sha256sum $B/* > $B/SHA256SUMS
```

- **VLAN 2 reaches this port**: run an active check, not a passive one. A NIC can filter tags until a VLAN device exists. Use a
  transient VLAN link with NO address: `ip link add link <nic0|bond0> name c2t0 type vlan id 2 && ip link set c2t0
  up && arping -0 -c 3 -I c2t0 192.168.2.1; ip link del c2t0`. If `vmbr0v2` already exists (a `tag=2` guest
  runs here), use `arping -0 -c 3 -I vmbr0v2 192.168.2.1` instead. No reply: stop, the trunk is not ready.
  Without `arping`, read the port profile in the controller.
- **The new files**, written beside the backups, never as `/etc/network/interfaces.new`:
  - `$B/interfaces.c2`: `vmbr0` keeps `bridge-ports <nic0|bond0>` and loses `address`/`gateway`. Add:

    ```
    auto <nic0|bond0>.2
    iface <nic0|bond0>.2 inet manual
    auto vmbr0v2
    iface vmbr0v2 inet static
        address 192.168.2.N/<24 or the host's prefix>
        gateway 192.168.2.1
        bridge-ports <nic0|bond0>.2
        bridge-stp off
        bridge-fd 0
    ```
  - `$B/hosts.c2`: `192.168.2.N <name>.internal <name>`, or `.localdomain` on the cloud hosts.
  - `$B/resolv.c2`: `nameserver 192.168.2.1`.
  - Then check the syntax with `ifup -a -s -i $B/interfaces.c2` (exit 0).
- **The revert** `$B/revert.sh` restores interfaces, hosts and resolv.conf from the directory it is given, then
  runs `ifreload -a`, retried while the ifupdown lock is held (see step 1), and writes the exit code to
  `revert.rc` in that directory. Its interfaces source is the backup PLUS a `vmbr0v2 inet manual` stanza with its
  `<uplink>.2` port, so a revert does not tear down a bridge a `tag=2` guest already uses (the registry CT on
  ai-node3, for example):

  ```bash
  cat > $B/revert.sh <<'EOF'
  #!/bin/sh
  # no set -e: ifreload's exit code is read below
  S=$1
  cp "$S/interfaces.revert" /etc/network/interfaces || exit 1
  cp "$S/hosts" /etc/hosts || exit 1
  cp "$S/resolv.conf" /etc/resolv.conf || exit 1
  n=0
  while :; do
    ifreload -a; rc=$?
    [ $rc -ne 89 ] && break               # 89 = the ifupdown lock is held; anything else is final
    n=$((n+1)); [ $n -ge 30 ] && break
    echo "ifupdown lock held, retry $n"; sleep 2
  done
  echo $rc > "$S/revert.rc"; exit $rc
  EOF
  chmod 700 $B/revert.sh
  { cat $B/interfaces; printf '\nauto <uplink>.2\niface <uplink>.2 inet manual\nauto vmbr0v2\niface vmbr0v2 inet manual\n    bridge-ports <uplink>.2\n    bridge-stp off\n    bridge-fd 0\n'; } > $B/interfaces.revert
  ifup -a -s -i $B/interfaces.revert
  ```

  **Dry-run it once with identical files**: `mkdir $B/same && cp /etc/network/interfaces $B/same/interfaces.revert
  && cp /etc/hosts /etc/resolv.conf $B/same/ && sh $B/revert.sh $B/same`. It must exit 0, `ip -br addr` must
  be unchanged, and `$B/same/revert.rc` must say `0`.
- **The apply** `$B/apply.sh` is the same retry for the change itself. It writes the exit code to `$B/<name>.rc`,
  so step 2 can wait for it however the session ends:

  ```bash
  cat > $B/apply.sh <<'EOF'
  #!/bin/sh
  # apply.sh <dir> <name>: ifreload -a, retried only while the ifupdown lock is held (exit 89); keeps its exit code
  n=0
  while :; do
    ifreload -a; rc=$?
    [ $rc -ne 89 ] && break
    n=$((n+1)); [ $n -ge 10 ] && break
    echo "ifupdown lock held, retry $n"; sleep 2
  done
  echo $rc > "$1/$2.rc"; exit $rc
  EOF
  chmod 700 $B/apply.sh
  ```
- The dead-man timer is NOT armed here: step 1 arms it, in the same script as the change, so its 600 s start
  counting at the change and not during the checks before it.

### Steps 1-6, in this order (the network first, corosync only after it is confirmed)

The moved host leaves the corosync membership at step 1: its old address is gone, and the peers still know it by
that address. It stays out until step 5, about 3-6 minutes. The other two hold quorum (2 of 3); `/etc/pve` on the
moved host is read-only in that time and its guests keep running (no HA resources: `ha-manager status` shows none,
so nothing fences).

**corosync does not change a known node's address on reload.** Rehearsed 2026-12-30 (corosync 3.1.9 in docker,
three nodes, two routed networks, no NAT; production runs 3.1.10-pve2). The peers refuse the edited file:
`new config has different address for link 0 (addr changed from A to B). Internal value was NOT changed`, and
`To reconfigure an interface it must be deleted and recreated`. They keep the old address in memory and reject
the moved host's packets (`Packet rejected from B:5405`), whatever file the moved host has. Restarting the peers one
at a time to force it is worse: with a partial mesh, no node had quorum for 64 s. That would leave `/etc/pve`
read-only on all three hosts. So the address changes in two reloads, never with a peer restart. First the
nodelist WITHOUT the moved host, then the nodelist with it at its new address. Only then does the moved host get
that file and restart. The rehearsal: the peers stayed quorate on every 1-second reading (votes 2 or 3), and the
moved host joined 1-3 s after its restart, both ways. The moved host is not a member while this runs, so pmxcfs
never writes the file there: step 5 copies it by hand. That is the admin guide's procedure for a node that
cannot rejoin ("Write Configuration When Not Quorate", pvecm chapter): edit the local copy
`/etc/corosync/corosync.conf` so corosync can start again, with the same content on all nodes. Taking a node out
of the corosync nodelist for a minute leaves `/etc/pve/nodes/<host>` alone. Only an explicit removal deletes
files there, and `pvecm delnode` does not delete them either.

1. **On the host**, one script: arm the dead-man timer, then install the new files and apply them **detached**
   (the dropped SSH session cannot cut the apply off):

   ```bash
   B=/root/c2-<host>-<HHMM>          # literal, from step 0
   set -e
   systemd-run --on-active=600 --timer-property=AccuracySec=1s --unit=c2-revert /bin/sh $B/revert.sh $B
   systemctl list-timers 'c2-revert*' --no-pager | grep -q c2-revert
   cp $B/interfaces.c2 /etc/network/interfaces && cp $B/hosts.c2 /etc/hosts && cp $B/resolv.c2 /etc/resolv.conf
   systemd-run --unit=c2-apply /bin/sh $B/apply.sh $B apply
   ```
   The retry is for the ifupdown lock. A host's `tb-link.timer` runs `ifup` every 30 s (at `:00` and `:30`) and
   holds `/run/network/.lock` while it does. An `ifreload -a` that starts in that moment fails at once with
   "Another instance of this program is already running" (exit 89) and changes nothing (S4, 2026-12-30: step 1
   at 21:08:00Z on ai-node1). `apply.sh` and `revert.sh` retry only that exit code. Any other code is final and
   is kept, so `$B/apply.rc` says what really happened. Start step 1 away from `:00` and `:30` as well. The revert
   can fire at any second, so its retry is what protects it.
2. From the workstation, within 2 minutes, a NEW session to `192.168.2.N`. First wait for the apply to finish
   (`systemd-run` returned as soon as it started it), then check:

   ```bash
   B=/root/c2-<host>-<HHMM>
   until [ -e $B/apply.rc ]; do sleep 1; done; cat $B/apply.rc     # 0
   ping -c 3 192.168.2.1; ip -br addr      # 192.168.2.N on vmbr0v2, and no 192.168.0.N
   ```
   If `192.168.2.N` does not answer, try the old address:
   - **`192.168.0.N` answers**: the apply changed nothing. In that session run the same `until` line, then read
     `cat $B/apply.rc` and `journalctl -u c2-apply --no-pager | tail -20`. The new files are already in place.
     Check how long the revert has left: `systemctl list-timers 'c2-revert*' --no-pager` (column LEFT).
     - With 4 minutes or more left, apply again under a new unit and result name, then do step 2 with
       `apply2.rc`: `systemd-run --unit=c2-apply2 /bin/sh $B/apply.sh $B apply2`.
     - With less, do not apply again: a revert in the middle of the checks would undo them. Let the revert
       fire, wait for `$B/revert.rc` (`0`), confirm `ip -br addr` shows `192.168.0.N` again, and start over at
       step 1 with new unit names (`c2-revert2`, `c2-apply3`) after `rm -f $B/apply*.rc $B/revert.rc`, so the
       `until` line waits for the new run. A failed transient unit keeps its name until `systemctl reset-failed`.
   - **Neither address answers**: the apply failed partway, or the new address does not work. Do nothing on the
     host. The revert fires 600 s after step 1 and restores the old files. Then reconnect to `192.168.0.N` and read `$B/revert.rc` and
     `journalctl -u c2-revert --no-pager | tail -20`. If the old address does not come back either, the way in
     is the host's local console.
3. Only then, in that session: `systemctl stop c2-revert.timer` (`c2-revert2.timer` after a start-over).
4. **On a quorate PEER** (still on Home): the two reloads. One script with its own directory. The generator
   writes both files from the live one and refuses unless the host has exactly one node block:

   ```bash
   P=/root/c2-corosync-<host>-<HHMMSS>   # literal, new, on the peer
   set -e
   mkdir $P && cp /etc/pve/corosync.conf $P/before.conf
   python3 - $P <host> 192.168.0.N 192.168.2.N <<'PY'
   import re, sys
   P, name, old, new = sys.argv[1:]
   lines = open(f"{P}/before.conf").read().split("\n")
   v = int(next(re.search(r"config_version: (\d+)", l).group(1) for l in lines if "config_version:" in l))
   def build(drop, addr, ver):
       out, buf, seen = [], None, 0
       for l in lines:
           s = l.strip()
           if buf is None and s == "node {":
               buf = [l]; continue
           if buf is not None:
               buf.append(l)
               if s == "}":
                   mine = any(x.strip() == f"name: {name}" for x in buf)
                   seen += mine
                   if not (mine and drop):
                       out += [x.replace(f"ring0_addr: {old}", f"ring0_addr: {addr}") if mine else x for x in buf]
                   buf = None
               continue
           out.append(re.sub(r"config_version: \d+$", f"config_version: {ver}", l))
       assert seen == 1, f"{name}: {seen} node blocks"
       return "\n".join(out)
   open(f"{P}/v1-without.conf", "w").write(build(True, None, v + 1))
   open(f"{P}/v2-readded.conf", "w").write(build(False, new, v + 2))
   PY
   diff $P/before.conf $P/v2-readded.conf | grep -c '^>' | grep -qx 2      # the address and the version only
   # 4a: without the host. pmxcfs writes /etc/corosync/corosync.conf on both peers and reloads corosync.
   cp $P/v1-without.conf /etc/pve/corosync.conf.new && mv /etc/pve/corosync.conf.new /etc/pve/corosync.conf
   sleep 10; cmp $P/v1-without.conf /etc/corosync/corosync.conf
   corosync-cmapctl -g totem.config_version; corosync-cmapctl nodelist. | grep -c '\.name ' ; pvecm status | grep -E 'Quorate|Expected votes'
   # 4b: the host back, at its new address.
   cp $P/v2-readded.conf /etc/pve/corosync.conf.new && mv /etc/pve/corosync.conf.new /etc/pve/corosync.conf
   sleep 10; cmp $P/v2-readded.conf /etc/corosync/corosync.conf
   corosync-cmapctl nodelist. | grep ring0_addr; pvecm status | grep -E 'Quorate|Expected votes|Total votes'
   sha256sum /etc/corosync/corosync.conf
   ```

   After 4a: config_version V+1, two nodes in the runtime nodelist, quorate, expected votes 2. After 4b: V+2, the
   host's `ring0_addr` is `192.168.2.N` in the RUNTIME nodelist (`corosync-cmapctl`), quorate (2 of 3). Check the
   same on the other peer (`corosync-cmapctl -g totem.config_version`, the `sha256sum`). If a peer did not reload,
   run `corosync-cfgtool -R` on it. Never restart a peer's corosync.
5. **On the moved host: the peer's file, by hand, then the restart.** From the workstation, copy the peer's
   `/etc/corosync/corosync.conf` (V+2) to the moved host as `/etc/corosync/corosync.conf.c2` (the file holds no key;
   `/etc/corosync/authkey` does not change). Then on the moved host, one script, with the peer's sha256 written in:

   ```bash
   B=/root/c2-<host>-<HHMM>          # literal
   set -e
   test "$(sha256sum < /etc/corosync/corosync.conf.c2 | cut -d' ' -f1)" = "<the peer's sha256>"
   cp /etc/corosync/corosync.conf $B/corosync.local.before
   mv /etc/corosync/corosync.conf.c2 /etc/corosync/corosync.conf
   systemctl restart corosync
   sleep 15; corosync-quorumtool -s | grep -E 'Quorate|Total votes'   # Yes, 3
   systemctl restart pve-cluster
   pvecm status | grep -E 'Quorate|Total votes'
   ```

   Then `pvecm status` (Config Version V+2, quorate, 3 votes) and `corosync-cfgtool -s` (link 0 connected to both
   other nodes) on all three. **If the moved host has not joined 3 minutes after its restart**, read without
   changing anything: `corosync-cmapctl nodelist. | grep ring0_addr` on both peers (the new address must be there),
   `journalctl -u corosync -n 30` on both sides (`Packet rejected` = a peer still holds the old address: run 4b's
   check again), and `tcpdump -ni vmbr0v2 udp port 5405 -c 10` on the moved host (packets both ways). Not solved
   within 10 minutes: the rollback below. All of it is remote, and none of it needs the console: the host stays
   reachable at `192.168.2.N`, and after the revert at `192.168.0.N`.
6. `pvecm updatecerts --force && systemctl restart pveproxy`. Then check:
   - `iptables -t nat -S | grep 10.55.0.254` carries both `192.168.0.0/24` and `192.168.2.0/24`;
   - `pvesm status` shows `qnap-nfs` active;
   - `mount | grep nfs`.

The relay SDN guard (`relay-agent-sdn-guard.path`, on hosts with `relay_agent_host_sdn_guard_state: present`)
watches `/etc/network/interfaces`. A change to that file alone, with the SDN file unchanged, is somebody's own
network edit: the guard judges it by the host's health, adopts it when green, and never undoes it
(`relay-agent-sdn-guard.py`, class `Change`). It does not undo H.

Why not a second corosync link on the Infra addresses first: a knet link needs a local address at both ends.
The Infra addresses do not exist on a host until it moves, and a host never holds a Home and an Infra address
at once (above). So a link1 on `192.168.2.x` has no two live ends until two hosts are on Infra, and it does not
keep the first moved host in the membership. It would also change corosync on all three hosts live, twice (add
link1, later drop link0), where this order changes one entry per host.

Rollback:
- Before step 3: the timer fires, or run `sh $B/revert.sh $B`.
- After step 4: run step 4 again on a quorate peer, the other way round (`192.168.2.N` -> `192.168.0.N`,
  versions V+3 and V+4). Run `sh $B/revert.sh $B` on the host. Then step 5 with that file: copy, check the
  sha256, move it into place, restart corosync, then pve-cluster.
## The bundle, in order

The details (times, verification commands) are in the C2 plan. The order is fixed:

1. Pre-gates:
   - the owner's yes;
   - the etcd gate (forfeit, snapshot in two domains);
   - CNPG primaries off this CP and this agent node, with replication healthy;
   - capacity on the remaining nodes (list what will go Pending and tell its owners; `cnpg-operator`
     Pending = stop);
   - no local-path PV on this CP, or the PV backed up with sha256 and its owner's disposition;
   - silences; relay told.
2. **The agent node**: stage its move patch pair (below; `--dry-run` first, filtered), drain it, then
   `talosctl shutdown`, then poll until `qm status` says stopped.
3. **The CP, drain only.** It stays an etcd member on Home.
4. **No storage left on either**: `kubectl get volumeattachments -o wide | grep -E '<cp>|<agent>'` is empty,
   `talosctl -e <ip> -n <ip> mounts | grep -c 10.55.0.254` is 0, and there are no `read-only` events. The wait is
   open-ended (Trident detaches take 2-5 min per volume).
5. **H** for the host.
6. **The agent node first, as the canary**: `qm set <vmid> --net0 virtio=<MAC>,bridge=vmbr0,firewall=0,tag=2
   --ipconfig0 ip=192.168.2.N/24,gw=192.168.2.1`, `qm cloudinit update <vmid>`, `qm start <vmid>`. Verify:
   - Ready with InternalIP `192.168.2.N`;
   - `get routes` shows `10.55.0.254` via the host's `192.168.2.N`;
   - a VolumeAttachment attaches;
   - no read-only events;
   - `kubectl get node <name> -L ailab.io/net-zone` shows `infra`;
   - ` -e <new> -n <new> get hostnamestatus` still names `talos-<node>` (it comes from the VM name through nocloud;
     a changed name registers a second Node object), and no new Node object appeared.
   It stays **cordoned until the Infra edge VIP answers** (`curl --resolve relay.chifor.me:443:192.168.2.51` = 200,
   after the CP of the first bundle has rejoined): its edge hosts point at `192.168.2.51`, and no rule lets Infra
   reach `192.168.0.51`.
7. **The CP**: the etcd gate, then stage its move patch pair (after the filtered `--dry-run`), then
   `$T -e <other> -n <cp> reset --graceful --system-labels-to-wipe EPHEMERAL --reboot=false`, then poll until stopped.
   **etcd is 2/2 from here.** Then the same `qm set` / `cloudinit update` / `qm start` as step 6.
   **No source NAT between the zones**: the etcd-ingress rule drops 2379-2380 from any source not in its list, so
   SNAT on the way Home<->Infra leaves the learner unable to sync (rehearsal 2026-12-30: 5 min stuck, promoted 6 s
   after the NAT was removed).
8. **Promotion within 10 minutes** of apid answering on the new address. Within the window, `etcd members`
   must show `https://192.168.2.4N:2380` with LEARNER false. Past 10 minutes, go to rung i at once.
9. Verify:
   - the etcd gate passes, 3/3;
   - the node's InternalIP is the new address and `ailab.io/net-zone` is `infra`;
   - Cilium health, the VolumeAttachments and Flux are clean.
   Then uncordon, and merge the bundle's values PR.
10. **The OpenBao rows**, in the same session. `openbao.lan.chifor.me` has no DNS record: five copies pin it to the CPs'
    addresses, live ones first (`openbao_agent` and `dev_worker` defaults, `dsh_codex_publisher`, `unifi_key.py`,
    `relay-image-sign.py`; `scripts/tests/test_openbao_rows_agree.py` holds them together). The moved CP's Home address
    is dead now and must go, and its Infra address must join the live ones at the top. A client walks the rows in
    order, and relay's report waits 15 s on each dead one. One PR changes all five. Then converge each host class that
    pins them: the dev workers and op1 (`dev-workers.yml`), the reviewers (`dsh_codex_publisher`). Both roles rewrite
    a marked block, so a dropped row disappears from `/etc/hosts` and the cloud-init template. After S4, only the
    three Infra addresses are left.

The move patches are rendered by one generator, so the rehearsal and production use the same files. They are a
**strategic merge pair, not JSON 6902**: the CP configs are multi-document (`NetworkDefaultActionConfig`,
`NetworkRuleConfig`), and `talosctl patch` refuses JSON 6902 on a multi-document config. A strategic merge appends
to lists, so `<node>-del.yaml` first deletes `machine.network.interfaces` and `machine.network.extraHostEntries`
(`$patch: delete`), and `<node>-set.yaml` writes them back whole: the template's interface with the new address,
the routes (the storage `/32` via the host's new address) and `vip.ip` on a CP; `extraHostEntries` with the new
edge VIP and the `cluster_hosts` aliases from `kubernetes/edge/lan-hosts.json`; the `ailab.io/net-zone` label; and
the etcd `listen-metrics-urls` on a CP. Both go in one call, the delete first:

```sh
$T -e $IP -n $IP patch mc --mode=staged -p @<node>-del.yaml -p @<node>-set.yaml --dry-run 2>&1 \
  | grep -E '^[-+]' | grep -vE '(key|crt|token|secret)'
$T -e $IP -n $IP patch mc --mode=staged -p @<node>-del.yaml -p @<node>-set.yaml
```

**Filter the dry run, always**: its context lines can sit next to the etcd CA key. Every `-` line in the filtered
diff must be one the move means to change (the old address, gateways, VIP, edge VIP, zone, metrics URL). Any other
`-` line is a key in the live interface that the template does not have (the rehearsal's showed `dhcpOptions`):
stop, and add it to the set file or decide it may go.
## The recovery ladder (no tofu)

Use the lowest rung that applies. Rung iii is the eyes for all of them.

- **i. A learner is not promoted within 10 minutes** (or `etcd members` shows the node missing):
  `$T -e <other> -n <other> etcd members`, then `etcd remove-member <id>`, then `$T -e <other> -n <new-ip> reset
  --graceful=false --system-labels-to-wipe EPHEMERAL --reboot`. It joins again. Give it another 10 minutes.
- **ii. The node is in maintenance mode** (STATE lost; apid answers only `--insecure`). Before the bundle, save
  the CP's running config on dev-operator, render its moved config there and validate it, printing nothing:

  ```bash
  umask 077
  talosctl -e <cp> -n <cp> get mc v1alpha1 -o jsonpath='{.spec}' > <saved>   # the raw multi-document config
  talosctl machineconfig patch <saved> -p @<node>-del.yaml -p @<node>-set.yaml -o <new>   # the pair, del first
  talosctl validate -m cloud --strict -c <new>
  ```

  Not `get machineconfig -o yaml`: that prints the resource wrapper (`metadata`/`spec`, and more than one
  resource), which `machineconfig patch` and `apply-config` do not read. `/system/state/config.yaml` is not
  readable on v1.14. Rehearsed 2026-12-30 on the throwaway cluster: 12.7 kB saved with three documents, the
  patch rc 0, "valid for cloud mode". Both files carry cluster secrets: keep them on dev-operator only, never
  on the workstation or in a transcript, and delete them after the last CP. Recovery: `talosctl apply-config
  --insecure -n 192.168.2.4N -f <new>` (nocloud's `ipconfig0` already gives the node its new address).
- **iii. See what the VM is doing**: `qm terminal <vmid>` on the host (the CP VMs have a serial device,
  `vms.tf`), or the Proxmox UI's noVNC console. "No BMC" is about the hypervisors, not the Talos VMs.
- **iv. Back to Home**: only with the host back on Home too. Revert H first (the rollback above), then stage
  the reverse patch, or `qm set` the node back to untagged `192.168.0.4N`. The etcd ingress list carries both
  address sets, so it can rejoin on either. A CP on `192.168.0.4N` while its host is on `192.168.2.N` has etcd
  but no storage: keep it cordoned until H is undone.
- **v. Rebuild the VM from tofu**: only if the CP state was moved off the workstation beforehand (the plan's D3)
  and the freeze above is lifted for that one target. Not available otherwise.
- **vi. Quorum lost** (a second CP fails during a 2/2 window): etcd disaster recovery from the latest snapshot
  (`talosctl bootstrap --recover-from=<snapshot>` on one CP, the Talos procedure), with the owner. This is why the
  snapshots exist in two failure domains.

## The API endpoint (S5): pin the issuer AND the audiences first

`cluster.controlPlane.endpoint` feeds two kube-apiserver flags, and production sets both to it today:
`--service-account-issuer=https://192.168.0.40:6443` and `--api-audiences=https://192.168.0.40:6443`. Moving the
endpoint to `192.168.2.40` with only the issuer pinned changes the audiences, and every token minted before is then
refused ("token audiences [old] is invalid for the target audiences [new]", rehearsal 2026-12-30): each pod's
projected token fails until the kubelet rotates it, up to an hour. So, in this order:

1. On each CP in turn, no reboot, the etcd gate between:
   ```yaml
   cluster:
     apiServer:
       extraArgs:
         service-account-issuer: https://192.168.0.40:6443
         api-audiences: https://192.168.0.40:6443
   ```
   Check after each: the two flags in `kube-apiserver-<cp>`'s args are unchanged (`kubectl -n kube-system get pod
   kube-apiserver-<cp> -o jsonpath='{.spec.containers[0].args}'`, those two flags only).
2. Then `cluster.controlPlane.endpoint: https://192.168.2.40:6443` on every node (no reboot; the rehearsal applied it
   on CPs and workers without one).
   **The VIP holder goes last, and its apply opens a ~45 s gap on the VIP.** On a CP the endpoint change rewrites the
   kube-apiserver static pod, so its kube-apiserver restarts about 40 s after the patch, with identical flags.
   (Step 1's pins change nothing: they equal what Talos already generates.) The VIP stays on its holder while that
   happens. In production (2026-12-30) `192.168.2.40:6443` refused every client from 22:09:29Z to ~22:10:15Z,
   including the dev workers' kubeconfigs, the workstation and k8stoken-sync.
   - Find the holder: `talosctl -n <cp> get addresses | grep 192.168.2.40/32`. Patch the other two CPs first.
   - Announce the gap before the holder's apply. `etcd forfeit-leadership` does not move the VIP: the VIP has its
     own election, separate from the etcd leader. In production the leader was cp3 and the VIP stayed on cp2.
     The holder gives the VIP up only on shutdown or reboot, or when its vip config is removed. That is not
     worth it for a no-reboot change.
   - Watch each CP at least 75 s after its apply, and go on only once `kube-apiserver-<cp>`'s container
     `startedAt` has moved and the pod is Ready. A 45 s watch closed before the restart.
   - Workers restart nothing: their KubePrism endpoints drop `192.168.0.40`, and no pod restarts.
   - A client that must not see the gap needs more than one endpoint (as KubePrism has), not the VIP alone.
3. The C7 gate: a token minted before passes TokenReview; every node's `get kubeprismstatuses` is healthy and
   `get kubeprismendpoints` lists `192.168.2.40`; OpenBao's Kubernetes login works; a freshly minted kubeconfig works;
   nodes Ready.

The cluster keeps `https://192.168.0.40:6443` as its token identity. It is a string; nothing has to answer there.

In tofu, S5's values PR sets `cluster_vip = "192.168.2.40"` in BOTH modules, `kubernetes/infra/variables.tf` and
`kubernetes/infra/agent-nodes/variables.tf` (the workers' cluster endpoint, `agent-nodes/talos.tf`, is built from
the second; with only the first, the next agent-nodes plan puts `192.168.0.40` back on every worker), and adds the
two pins as an `apiServer.extraArgs` patch, so the next CP plan matches what is live. The same PR carries the relay
host-run places that name the endpoint (`scripts/relay-agent-host-run/`): `test_relay_agent_host_run` is red with
either half alone. That plan also replaces
`talos_cluster_kubeconfig.this`: `terraform_data.cluster_endpoint` changes with the endpoint and
`replace_triggered_by` re-fetches the kubeconfig. The provider fetches again only on create or near the client
certificate's expiry, never on an endpoint change, so without this `_out/kubeconfig` would keep naming
`192.168.0.40`. The fetch runs after the machine-config apply and dials cp1's current address: the resource no
longer ignores changes to `node`/`endpoint`, which an address change updates in place with no fetch. Until that
apply, the kubeconfig and talosconfig in use are edited by hand (`kubectl config set-cluster ... --server
https://192.168.2.40:6443`; talosctl endpoints are the CPs' own addresses).

## The nodes' flows to Home and to the hypervisors (for the final zone rules)

The `.0.x` side of every row that also gives an address after a move is history: write no zone rule from it, and
read the live address from `docs/network-plan.md`. Such a row reads `old (new after <step>)`. The steps are S2 to
S5 of this runbook; C2 for the registry, the model servers and the edge VIP; C1 for the Lab guests; and C3 for the
cloudlab hosts.

This section was first read from main at `058e3062c` (2026-12-30, 14:42Z), before S2: the hypervisors, the Talos
nodes, the registry, the model servers and the edge VIP were all still on Home, and C1 was moving the Lab guests
that day. S2 moved ai-node2, then agent-node-2 (15:10Z) and cp2 (15:14Z). With no rule, cp2 at `.2.42` could not
pull from `registry.chifor.me` (`dial tcp 192.168.0.36:443: i/o timeout`) until 15:17:59Z, and two relay-agent-vm
jobs on cp2 failed `transport` before T1 (see F11). The rows, paths and line numbers were read again from main at
`70850ea1b` on 2027-01-01, after S5, C1, C3 and the rest of C2. F5's port, R4's NodePort, the relay pods'
tolerations, F18's live config and the N rows were read from the cluster, Proxmox and the nodes the same day.

A pod leaves the cluster with its node's address, so every flow below comes from a Talos node's address. The
networking change opened two temporary rules during S2 (2026-12-30): T1, `Infra` cluster nodes -> Home
`192.168.0.0/23`, all; and T2, Home cluster nodes -> the `Infra` hypervisors `.2.2-.4`, all. Both are deleted after
S4. Each line below is one flow that a final rule must carry, or that moved into `Infra` with its target. Since C3,
F6 to F13 stay inside `Infra`, as F1 does from every node but `relay-worker-1`, and F5 goes through the node's own
hypervisor: none of these needs a zone rule. The final rules carry F1 from `relay-worker-1` (Home `.0.52` ->
`.2.36`, tcp/443), the flows to Home (F2 to F4), the flows to Lab (F14 to F17 and F19; F18 goes with dsh, see its
row), the N rows (`relay-worker-1` and the `Infra` nodes) and the R rows.

Sources: **CP** means the pods that can run on the control planes (most workloads); **AG** means the agent nodes
(tainted `dedicated=agent`: llm-router, relay); **all** means every Talos node itself (containerd, kubelet, the
DaemonSets). No pod of relay-agent-jobs or relay-agent-iac tolerates `dedicated=agent`: none of their manifests
sets a toleration, and none of their live pods had one on 2027-01-01. So F10 and F11 come from CP only. F1, the one
**all** row, also comes from `relay-worker-1`, which stays on Home (`.0.52`): from that node, F1 crosses into
`Infra`, and a final rule carries it. That node's other flows with the `Infra` nodes are the N rows below.

| # | From | To | Port | Used by (path at main) |
| --- | --- | --- | --- | --- |
| F1 | all | registry `.0.36` (`.2.36` after C2) | tcp/443 | containerd pulls from `registry.chifor.me`; `kubernetes/apps/infrastructure/workbricks-release/signer-network-policy.yaml:31,33`; `kubernetes/apps/apps/renovate/config-configmap.yaml:52` |
| F2 | CP | NAS `.1.225` | tcp/7070 | versitygw S3: `kubernetes/apps/backup/velero/helmrelease.yaml:186`, `kubernetes/apps/backup/talos-backup/cronjob.yaml:39`, `kubernetes/apps/backup/talos-backup/prune-cronjob.yaml:54`, `kubernetes/apps/backup/talos-backup/versitygw-probe.yaml:119`, `kubernetes/apps/backup/backup-offsite/rclone-openbao-cronjob.yaml:103`, `kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml:56`, `kubernetes/apps/infrastructure/security/openbao/raft-snapshot.yaml:461,535` |
| F3 | CP | NAS `.1.225` | tcp/443 | the QNAP UI behind `kubernetes/apps/apps/edge/cloudflared.yaml:126` and `kubernetes/apps/apps/edge/proxy/Caddyfile:583,1025`; gatus `kubernetes/apps/apps/gatus/configmap.yaml:474` |
| F4 | CP | NAS `.1.225` | udp/161 | `kubernetes/apps/infrastructure/monitoring/qnap-snmp-exporter.yaml:242` |
| F5 | CP | the NAS HTTP API on the storage fabric, `10.55.0.254`, through the node's own hypervisor (`ansible/roles/storage_router`) | tcp/8080 | trident-controller, `kubernetes/apps/qnap-storage/backend.yaml:5-12`. `storageAddress` and `port` are in `kubernetes/apps/qnap-storage/backend-secret.sops.yaml`; the port was read on 2027-01-01 from the controller's session log (`Host=10.55.0.254 Port=8080`). The iSCSI data path (all, tcp/3260) takes the same way; `relay-worker-1` has none (see the N rows). Not carried, on purpose: the `.1.225` fallback that `backend.yaml` documents. Using it means changing `storageAddress`, and that change adds its own rules: all -> `.1.225` tcp/3260 (iscsid runs on the node) and CP -> `.1.225` for the API |
| F6 | AG, CP | model servers `.0.26` (`.2.26` after C2, cloud-llm-3), `.0.27` (`.2.27` after C2, cloud-exec-1), `.0.28` (`.2.28` after C2, cloud-exec-2) | tcp/8080 to `.2.26` and `.2.27`, tcp/18020 to `.2.28`, and no other port: the Home rule's 8081, 11434, 1234 and 8000 are not carried | the router's egress, `kubernetes/apps/apps/llm-router/router.yaml:543-551` (the Home rule, `:526-535`, and the discovery list, `:349-350`, still name the Home side; the list moves at the next router roll, `:536-542`); `kubernetes/apps/apps/ai/litellm.yaml:357,371,400,465,471`; `kubernetes/apps/apps/ai/litellm-local.yaml:68,83`; gatus `kubernetes/apps/apps/gatus/configmap.yaml:149,326` |
| F7 | CP | model servers `.0.26` (`.2.26` after C2) and `.0.27` (`.2.27` after C2); not `.2.28` | tcp/9100 | Prometheus, `kubernetes/apps/infrastructure/monitoring/cloud-vllm-lxc.yaml:45-46` |
| F8 | CP | Proxmox hosts `.0.2` (`.2.2` after S4), `.0.3` (`.2.3` after S2), `.0.4` (`.2.4` after S3): all three | tcp/9100 | Prometheus, `kubernetes/apps/infrastructure/monitoring/proxmox-node.yaml:27-29` |
| F9 | CP | Proxmox host `.0.2` (ai-node2 `.2.3` after S2 for the exporter and the UI; ai-node1 `.2.2` after S4 for gatus) | tcp/8006 | `kubernetes/apps/infrastructure/monitoring/pve-exporter.yaml:77`; the Proxmox UI behind `kubernetes/apps/apps/edge/cloudflared.yaml:123` and `kubernetes/apps/apps/edge/proxy/Caddyfile:571,1014`; gatus `kubernetes/apps/apps/gatus/configmap.yaml:469` |
| F10 | CP | ai-node3 `.0.4` (`.2.4` after S3) | tcp/8006 | relay-agent-iac's tofu runners (`runnerPodTemplate` in `kubernetes/apps/relay-agent-iac/vm/terraform-pool.yaml:75`, `kubernetes/apps/relay-agent-iac/vm/terraform-template.yaml:78` and `kubernetes/apps/relay-agent-iac/sdn/terraform-sdn.yaml:115`): `kubernetes/apps/relay-agent-iac/site/site-values.yaml:57,61`, `kubernetes/apps/relay-agent-iac/networkpolicy.yaml:39-40,92-93` (the CIDR is `pve_api_cidr`, `kubernetes/apps/relay-agent-iac/kustomization.yaml:29-31`) |
| F11 | CP | ai-node3 `.0.4` (`.2.4` after S3) | tcp/8006 | the relay-agent-vm Jobs (image build, parity probe) and the R1 gate, `kubernetes/apps/relay-agent-jobs/networkpolicy.yaml:29-32,80-83` (the CIDR is `pve_api_cidr`, `kubernetes/apps/relay-agent-jobs/probe-config.yaml:45`); outside the cluster their egress allows nothing else. Relay's statement of 2027-01-01: this is the only node-sourced flow of their Jobs; the addresses in `probe-config.yaml` are tried from the agent VM, not from a node; and the two cp2 `transport` failures of S2 were this flow before T1 |
| F12 | CP | cloudlab hosts `.0.20`-`.0.22` (`.2.20`-`.2.22` after C3) | tcp/8006 | cloud-power, `kubernetes/apps/apps/cloud-power/app.py:65-67,204,232` |
| F13 | CP | cloudlab hosts, Wake-on-LAN | udp broadcast to `255.255.255.255` and `192.168.2.255` (before C3 also `.0.255` and `.1.255`) | cloud-power-wol (hostNetwork, `kubernetes/apps/apps/cloud-power/deployment.yaml:151`), `kubernetes/apps/apps/cloud-power/app.py:150,171`. A broadcast does not leave its VLAN. Since C2 and C3 the sender's node and the hosts are both on `Infra`, so no zone rule has to carry it |
| F14 | CP | dev-workers `.0.8`-`.0.11` (`.3.8`-`.3.11` after C1) | tcp/443 | `kubernetes/apps/apps/edge/cloudflared.yaml:99-109`, `kubernetes/apps/apps/edge/proxy/Caddyfile:401,414,427,440,859,871,883,895`, gatus `kubernetes/apps/apps/gatus/configmap.yaml:486,493,500,507` |
| F15 | CP | dev-workers `.0.8`-`.0.11` (`.3.8`-`.3.11`), CI runners `.0.14`-`.0.19` and `.0.31` (`.3.14`-`.3.19` and `.3.31`), reviewers `.0.24` / `.0.25` (`.3.24` / `.3.25`), all after C1 | tcp/9100 | Prometheus: `kubernetes/apps/infrastructure/monitoring/dev-workers-node.yaml:26-29`, `kubernetes/apps/infrastructure/monitoring/ci-runners-node.yaml:39-43,54,67`, `kubernetes/apps/infrastructure/monitoring/reviewers-node.yaml:27-28` |
| F16 | CP | reviewers `.0.24` / `.0.25` (`.3.24` / `.3.25` after C1) | tcp/12345 | Prometheus (alloy), `kubernetes/apps/infrastructure/monitoring/reviewers-node.yaml:58-59` |
| F17 | CP | reviewers `.0.24` / `.0.25` (`.3.24` / `.3.25` after C1) | tcp/8477 | Gitea's org webhooks; Gitea's outbound host list is `kubernetes/apps/apps/gitea/gitea.yaml:250-255` (`ALLOWED_HOST_LIST`) |
| F18 | CP | ci-runner-1 `.0.14` (`.3.14` after C1); the conductor still dials `192.168.0.14` | tcp/22 | the dsh conductor's validation host, `kubernetes/apps/apps/dsh/conductor.runtime.json:27` (`"host":"192.168.0.14"`), generated into a ConfigMap by `kubernetes/apps/apps/dsh/kustomization.yaml:37` and read through `DSH_TEAM_CONDUCTOR_CONFIG`, `kubernetes/apps/apps/dsh/deployment.yaml:594`. The live address is `192.168.0.14`: the running ConfigMap (`dsh-conductor-release-f4k9545g56`) names it. That Home address is free since 2026-12-31 (`docs/network-plan.md:87`) and did not answer on 2027-01-01; ci-runner-1 is `192.168.3.14` (`kubernetes/apps/infrastructure/monitoring/ci-runners-node.yaml:39`). No final rule carries F18, and deleting T1 changes nothing for it: dsh is retired (owner decision of 2026-12-26, `docs/runbooks/dsh.md:671`), its validator image pin left ci-runner-1 in C1 (`docs/runbooks/dsh.md:667-678`), and the conductor's config goes with the retirement (`docs/runbooks/dev-workers.md:256-258`) |
| F19 | CP | cloud CI runners on Lab (`192.168.3.x`, since C1) | tcp/9100 | Prometheus, `kubernetes/apps/infrastructure/monitoring/ci-runners-cloud.yaml:43-44,47-49,79-83,115-121` (the C1 copies, T3) |

The first read's F20, the tunnel's route to the Home /24, went away with the Tailscale subnet router on 2026-12-31
(#3004).

`relay-worker-1` and the `Infra` nodes. `relay-worker-1` stays on Home (`.0.52`). It is VM 4304 on ai-node3 (`.2.4`
since S3), on the untagged bridge (`ipconfig0 ip=192.168.0.52/24`). It has been stopped since the C2 power change
of 2026-12-30 (15:54Z; the fields are `kubernetes/infra/agent-nodes/relay-workers.tf:21-27`, and `onboot` is 0),
and it is not in the node list, so today no rule carries any flow of it. When it runs, it exchanges N1 to N8 with
the `Infra` nodes (the CPs `.2.41`-`.2.43`, the agent nodes `.2.47`-`.2.49`), each in the direction given, and the
final rules carry them; T1 covers the ones that start on an `Infra` node. Cilium runs in tunnel mode:
`kubernetes/infra/bootstrap/cilium-values.yaml` sets no `routingMode` or `tunnelProtocol`, and the live
`kube-system/cilium-config` reads `routing-mode: tunnel`, `tunnel-protocol: vxlan` and no `tunnel-port`, so VXLAN
on Cilium's default port. Prometheus, hubble-relay and metrics-server are pods (all three on cp3 on 2027-01-01):
the source of N3 to N6 is whichever `Infra` node runs them. Each port below was seen listening on agent-node-1 or
cp1 (`talosctl netstat`, 2027-01-01).

Its storage path needs no row. No pod that the pool takes mounts a PVC (the relay agent and egress-proxy
Deployments and the canary pods, read on 2027-01-01), so the node attaches no Trident volume and opens no iSCSI
session. The trident-controller sets no toleration and cannot run there, so there is no tcp/8080 from it either.
The storage DaemonSets that tolerate every taint (`trident-node-linux`, `csi-nfs-node`) run there and mount only
what a pod there uses. The node's route to `10.55.0.254/32` goes through its hypervisor
(`kubernetes/infra/agent-nodes/machine-config/relay-worker.yaml.tftpl:23-24`, `host_ip`), and since S3 ai-node3 has
only its `Infra` address: a volume on this node would change that route first, not a zone rule.

| # | From | To | Port | Set where |
| --- | --- | --- | --- | --- |
| N1 | the `Infra` nodes and `.0.52`, both ways | each other | udp/8472 | the VXLAN overlay, which carries every packet between a pod on `.0.52` and a pod on another node: Cilium's default port for `tunnel-protocol: vxlan` (the live `cilium-config`; `cilium-values.yaml` sets no tunnel option) |
| N2 | the `Infra` nodes and `.0.52`, both ways | each other | tcp/4240, ICMP echo | Cilium's node health checks: the live `enable-health-checking: true` and `health-check-icmp-failure-threshold: 3`; 4240 is Cilium's default |
| N3 | `Infra` nodes (hubble-relay) | `.0.52` | tcp/4244 | the Hubble peer: the live `hubble-listen-address: :4244`; hubble-relay is turned on in `kubernetes/infra/bootstrap/cilium-values.yaml:64-65` |
| N4 | `Infra` nodes (Prometheus) | `.0.52` | tcp/9965 | Hubble's metrics, `kubernetes/infra/bootstrap/cilium-values.yaml:58-63` (the live `hubble-metrics-server: :9965`), scraped by `kubernetes/apps/infrastructure/monitoring/hubble-metrics-servicemonitor.yaml:1,19` |
| N5 | `Infra` nodes (Prometheus) | `.0.52` | tcp/9100 | node-exporter, the DaemonSet of `kubernetes/apps/infrastructure/monitoring/kube-prometheus-stack.yaml` at the chart's port (live: 9100, and it tolerates every `NoSchedule` taint) |
| N6 | the CPs (the API server: logs, exec, port-forward); `Infra` nodes (Prometheus, metrics-server) | `.0.52` | tcp/10250 | the kubelet, at its default port: the chart's ServiceMonitor `kube-prometheus-stack-kubelet`, and `kubernetes/apps/infrastructure/monitoring/metrics-server.yaml` |
| N7 | `.0.52` | the API VIP `.2.40` and the CPs `.2.41`-`.2.43` | tcp/6443 | the kubelet and Cilium through KubePrism on `localhost:7445` (`kubernetes/infra/bootstrap/cilium-values.yaml:39-40`), which balances over the CPs and the cluster endpoint `https://${var.cluster_vip}:6443` (`kubernetes/infra/agent-nodes/talos.tf:21`; `cluster_vip` is `192.168.2.40`, `kubernetes/infra/agent-nodes/variables.tf:113-118`); the node's pods through the `kubernetes` Service, whose endpoints are the CPs (live) |
| N8 | `.0.52` | the CPs `.2.41`-`.2.43` (by their addresses or the VIP `.2.40`) | tcp/50001 | trustd, which signs the worker's certificates when it boots: Talos's own port, set nowhere in the repo |

The other direction: Home and Lab clients to the nodes, and to the registry (R6). The final rules must also carry
these. A client on `Infra`, such as dev-operator, reaches the same targets inside its own network.

| # | From | To | Port | Used by |
| --- | --- | --- | --- | --- |
| R1 | dev-workers, reviewers, the relay agent hosts, dev-operator | the CPs `.0.41`-`.0.43` (`.2.41`-`.2.43` after S2-S4) | tcp/30820 | OpenBao's LAN NodePort, `kubernetes/apps/infrastructure/security/openbao/openbao-lan.yaml:49`; the `openbao.lan.chifor.me` rows of `ansible/roles/dev_worker/defaults/main.yml:513-515`, `ansible/roles/openbao_agent/defaults/main.yml:23-25` and `ansible/roles/dsh_codex_publisher/tasks/main.yml:12-14`; `scripts/relay_agent_bootstrap_lib.py:445` reads the same rows |
| R2 | the operator's machine (the workstation, I1, or dev-operator), runners for platform's load CI | the CPs | tcp/30090 | prometheus-lan, `kubernetes/apps/infrastructure/monitoring/prometheus-lan.yaml:51`: `scripts/check-router-rollout.py:17`, `scripts/dashboard-preview.py:43`, `scripts/relay_agent_trial_check.py:40`; platform's `LOAD_PROM_URL` / `LOAD_PROM_RW_URL` repo variables |
| R3 | reviewers (alloy), the operator's machine | the CPs (the reviewers' alloy pushes to cp2, `.2.42`) | tcp/30310 | loki-lan, `kubernetes/apps/infrastructure/monitoring/loki-lan.yaml:49`; `ansible/roles/journal_ship/defaults/main.yml:26`, enabled in `ansible/host_vars/reviewer-1.yml:62` and `ansible/host_vars/reviewer-2.yml:17`; `scripts/relay_agent_trial_check.py:40`, one line that names both of its ports, Prometheus's and Loki's |
| R4 | the CI runners | the CPs | tcp/30830 | the NodePort of `relay-agent-report-lan` (30830 -> 8443, read live on 2027-01-01), `kubernetes/apps/relay-agent-release/report-server.yaml:128,136`. Its clients run in CI: `.gitea/workflows/relay-agent-host-release.yaml:163`, `.gitea/workflows/relay-agent-plan-review.yaml:89`, `.gitea/workflows/relay-agent-pairing-review.yaml:71`, through `scripts/relay_agent_report.py:13-16` (the Service's `nodePort`, and the node addresses of `openbao_agent`) |
| R5 | dev-workers, CI runners, every LAN client of `git.chifor.me` and the other edge names | edge VIP `.0.51` (`.2.51` after C2) | tcp/443 | the LAN-direct records (`kubernetes/edge/hostnames.yaml:79`, `docs/standards/edge-ingress.md`) |
| R6 | dev-workers, CI runners | registry `.0.36` (`.2.36` after C2) | tcp/443 | Docker logins and pulls: `ansible/roles/dev_worker/defaults/main.yml:504` (`dev_worker_registry_host`), the runners' jobs |
| R7 | the workstation (I1), dev-operator | API VIP `.0.40` (`.2.40` after S5) | tcp/6443 | kubectl, Flux tooling |
| R8 | the workstation (I1), dev-operator | each node's own address: the CPs `.0.41`-`.0.43` (`.2.41`-`.2.43` after S2-S4), the agent nodes `.0.47`-`.0.49` (`.2.47`-`.2.49` after S2-S4), `relay-worker-1` `.0.52` (stays on Home) | tcp/50000 | the Talos API: talosctl names each node (`-e <ip> -n <ip>`, "Rules for the whole move" above), `scripts/talos-upgrade-node.sh:57,187`. From dev-operator only `relay-worker-1` crosses a zone; from the workstation every node but `relay-worker-1` does |
| R9 | dev-workers | the CPs | tcp/30400 | litellm-lan, `kubernetes/apps/apps/ai/litellm-local.yaml:250`; the fleet's diagnostic key, `docs/runbooks/openbao-dev-workers.md:151-153` |
| R10 | CI runners (platform's `upload-s3-artifact`), dev-workers (the read-only reader) | the CPs | tcp/30900 | platform's `ci-objectstore` NodePort in `strive-ailab` (read live on 2027-01-01); `docs/runbooks/openbao-dev-workers.md:201-203` |

Hypervisor to hypervisor, only while the hosts are mixed (intra-`Infra` after S4): corosync knet link0 udp/5405
(the H steps above), ssh tcp/22 and the API tcp/8006 between hosts (`pvecm updatecerts`, pveproxy forwarding). Each
hypervisor's NFS mount of `qnap-nfs` is I3 of the networking draft.
