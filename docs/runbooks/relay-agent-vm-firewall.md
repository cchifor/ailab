# Runbook: Proxmox firewall as code, disabled, and the Relay agent VM security group

Status: **DRAFT, nothing planned and nothing applied.** No command on this page has been run against
the estate. The OpenTofu resource and attribute names were read in the `bpg/proxmox` provider's
documentation at v0.125.1 and were **not** validated against a provider binary. Every step that rests
on an unproved fact says so, and [What is not proved](#what-is-not-proved) lists them together.

This is stage S21b of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, sections A5 and B). It writes the Proxmox firewall
configuration **with the datacenter firewall still off**, and the `relay-agent-egress` security group
that every agent VM NIC will carry. It does not turn the firewall on. That is S21c, in an
owner-approved window (OA4).

Every step here is an operator act. Nothing is run by an agent session, by CI or from a dev-worker.

## What this stage changes

| File on the hosts | What is written | Effect while `enable` is 0 |
| --- | --- | --- |
| `/etc/pve/firewall/cluster.fw` `[OPTIONS]` | `enable: 0`, `policy_in: ACCEPT`, `policy_out: ACCEPT`, `policy_forward: ACCEPT`, the log rate limit | None |
| `/etc/pve/firewall/cluster.fw` IP sets | `management`, `vm-agent-nodes`, `cluster-links`, `storage-peers`, `agent-public-v4` | None |
| `/etc/pve/firewall/cluster.fw` `[RULES]` | Ten host accepts: 8006, 22, corosync, migration, the NAS | None |
| `/etc/pve/firewall/cluster.fw` `[group relay-agent-egress]` | The agent egress policy of plan A5 | None |
| `/etc/pve/nodes/<node>/host.fw` `[OPTIONS]` | `enable: 1`, `nf_conntrack_allow_invalid: 1`, `nftables: 0` | None |

The firewall is off today and has never been configured: `pve-firewall status` reads
`disabled/running` and `/etc/pve/firewall/` is empty (operator, 2026-12-25 about 07:00Z). After this
stage the status must still read `disabled/running` on all three hosts. That is the success measure.

It does not touch a guest. No NIC flag and no VM-level firewall file is written; the template carries
those (S18b). It does not write the forward rules for agent traffic: the host outer filter does (S20e).

## What is where

| Thing | Where |
| --- | --- |
| The module (own state, own lock) | `kubernetes/infra/relay-agent-firewall/` |
| The switches: `enable` 0, the policies, the host options | `kubernetes/infra/relay-agent-firewall/stage.json` |
| What the inventory supplies | `kubernetes/infra/relay-agent-firewall/inputs.yaml` |
| The estate allows | `kubernetes/infra/relay-agent-identity/agent-pins.yaml`, read through `scripts/edge/agent_pins.py` (S20a) |
| OpenTofu with the CA of the API, for `plan`, `apply` and `destroy` | `kubernetes/infra/relay-agent-firewall/tofu.sh` |
| The compiler, the checks, the hash | `scripts/relay_agent_firewall.py` |
| The CI test (workflow `script-tests`) | `scripts/tests/test_relay_agent_firewall.py` |
| What the compiler writes, committed | `kubernetes/infra/relay-agent-firewall/generated/` |

`generated/` does not exist in this draft. It cannot: the VNet gateway addresses and the inventory
values are not known yet, and the hash depends on the gateway addresses. The CI test fails if
`generated/` exists while any input is unset, so a hash compiled from incomplete data cannot be merged.

## Values the S21a inventory must supply

Each is a key of `inputs.yaml` with the value `null` today. The compiler refuses to compile while one
is unset, and `check` refuses a wrong value as soon as it is filled in, also while others are still
unset. None is a secret. All commands are read-only, on each host as root
(`python scripts/node-ssh.py <192.168.0.2|.3|.4> "<cmd>"`).

| Key | Read with | Used for |
| --- | --- | --- |
| `source` | The path and commit of `results/s21a-inventory.md` | Traceability |
| `read_at` | The UTC time of the reading, quoted | Traceability |
| `pve_firewall_version` | `dpkg-query -W pve-docs qemu-server pve-firewall libpve-network-perl` | Which `pve-firewall` the read-back ran against. The three hosts must agree |
| `firewall_backend` | `pve-firewall status`; `systemctl is-active proxmox-firewall`; `grep -Hs nftables /etc/pve/nodes/*/host.fw`; `iptables -V` | Must be `iptables`. The compiler refuses `nftables`: this stage writes `nftables: 0` |
| `bridge_nf_call_iptables` | `sysctl -n net.bridge.bridge-nf-call-iptables` | Recorded for S21c: whether bridged guest traffic crosses the host chains |
| `conntrack` | `sysctl -n net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max` | Recorded for S21c; the compiler warns at half the maximum |
| `nics_with_firewall` | `grep -H 'firewall=1' /etc/pve/nodes/*/qemu-server/*.conf /etc/pve/nodes/*/lxc/*.conf` | Each one needs a reason: S21c starts filtering it |
| `storage_peers` | `pvesm status`; `grep -A6 -E '^(nfs\|iscsi)' /etc/pve/storage.cfg`; `findmnt -t nfs,nfs4`; `iscsiadm -m session` | The `storage-peers` set |

`corosync_link_networks` and `migration_networks` (the `management` and `cluster-links` sets) are not in this file
and nobody types them: the owner bootstrap reads them on the host, the automation's pull request commits them to
`kubernetes/infra/relay-agent-identity/host-facts.yaml`, and the compiler reads them there
([relay-agent-automation.md](relay-agent-automation.md), "Host facts").

Two more values come from elsewhere:

| Value | From | Where it goes |
| --- | --- | --- |
| The three VNet gateway addresses | `kubernetes/infra/relay-agent-sdn/vnets.yaml`, decided | Nowhere else: the pin table takes them from there |
| `vm_agent_node_addresses` | S34: the Kubernetes nodes that may run the VM agent | `inputs.yaml`. `[]` is accepted now; it must be filled before S21d |

## The credential

The identity that applies this module is the separate operator credential of plan S20b. The owner
mints it, or approves the mint (OA2). It is never given to CI, to Relay or to a dev-worker, and it is
not the Relay VM agent's token. It goes in `terraform.tfvars` (gitignored) on the applying machine
and nowhere else. Where the apply runs is the owner's answer to OA1: the workstation after its memory
test passes, or the owner's Windows VM `.38`.

It needs to write the cluster firewall (options, IP sets, rules, groups) and each node's firewall
options. From general knowledge that is `Sys.Modify` on `/` and on `/nodes/<node>`, plus `Sys.Audit`
to read; this was not checked against the 9.2.2 API schema. `tofu plan` is a read and fails with a
403 if the read privilege is missing, which is the safe way to find out.

## The certificate of the API

Every command that goes through `tofu.sh` verifies the certificate of the Proxmox API: `insecure = false` is
written in `providers.tf`, and there is no variable for it. The hosts' certificates are signed by the cluster's own
CA. Its certificate is public and is `proxmox_ca_certificate` of
`kubernetes/infra/relay-agent-identity/host-facts.yaml`: the automation reports it and a person reviews
the pull request ([relay-agent-automation.md](relay-agent-automation.md), "Host facts").

The applying machine trusts that CA for one command at a time, and nobody installs or copies a
certificate: `tofu.sh` writes the reviewed CA into a directory of the run and names it in `SSL_CERT_FILE`
and in `SSL_CERT_DIR`. Both, because with one of them the machine's own public CAs are still read from the
other place: during these commands only the hosts' CA counts. `tofu.sh` refuses to run while the CA is not
reported, and it removes the provider's own environment variables (`PROXMOX_VE_*`, `PM_VE_*`), which could
say something else than the module. Run `plan`, `apply` and `destroy` through it and never with `tofu`
alone. `tofu init` is the one command without it: it asks the registry, which has a public certificate.

- It runs on **Linux** with `bash`, `tofu`, and `python3` with PyYAML. On a Windows machine that is its
  WSL distribution: a Windows program may ask the Windows certificate store and read neither variable.
- The endpoint is `https://<ansible_host of the node in inventory/hosts.yml>:8006/`, written exactly like
  this. `variables.tf` refuses every other value, `http` too, before anything is sent. The certificate has to
  name that address.
- An `x509` error stops the command before the token is sent. The error says which check failed: the date
  (look at the clock of this machine too), the address, or the signer. An unknown signer means that the
  hosts' CA is not the one reported, or that something else answers. Find out which; if the hosts' CA was
  renewed, the automation reports the new one.

## Preconditions

Stop if any one does not hold.

1. `results/s21a-inventory.md` exists for all three hosts and `inputs.yaml` is filled from it.
2. `python scripts/edge/agent_pins.py check --complete` exits 0 (the three gateways come from
   `vnets.yaml`).
3. `python scripts/relay_agent_firewall.py check --require-complete` exits 0, and `generated/` is
   committed in the pull request with CI (`script-tests`) green.
4. The pull request is merged. The plan of step 3 below was attached to it and reviewed.
5. OA1 is answered and the credential of OA2 exists.
6. `proxmox_ca_certificate` of `kubernetes/infra/relay-agent-identity/host-facts.yaml` is reported:
   `python scripts/relay_agent_host_facts.py check` does not name it as not reported yet. It is empty
   today, and without it `tofu.sh` runs nothing.
7. `firewall_backend` is `iptables` on all three hosts.
8. **No agent VM exists.** Both pools are empty or absent:
   `pvesh get /pools/relay-agent-vms --output-format json` and the same for `relay-agent-vms-build`.
   The dead-man timer below is armed only while that holds (plan A5).
9. Nothing else has written the firewall configuration since the inventory:
   `ls -la /etc/pve/firewall/` is empty and no `/etc/pve/nodes/*/host.fw` exists. If either exists,
   stop: import it first, do not overwrite it.
10. The operator has an SSH session open on each of the three hosts before step 2, and keeps it open
    to the end. The owner is told the apply is starting. This stage is not one of the OA4 windows,
    because nothing is enabled, but it writes to `/etc/pve` on a cluster whose control-plane disks are
    on the NAS.

## Before the pull request merges

On the drafting machine, with no credential:

```bash
python scripts/edge/agent_pins.py check --complete
python scripts/relay_agent_firewall.py render
python scripts/relay_agent_firewall.py check --require-complete
python -m unittest discover -s scripts/tests -p "test_relay_agent_firewall.py" -v
tofu -chdir=kubernetes/infra/relay-agent-firewall fmt -check
```

Read `generated/relay-agent-egress.cluster.fw` in the diff. It is the policy in the order of plan A5:
the IPv6 drop; the edge VIP on tcp/443; port 53 to each VNet gateway, then a drop of port 53 to
anything else; the eleven hard-deny networks; ports 25, 465, 587 and 853; the internet through `agent-public-v4`; the
default drop. Commit `generated/` in the same pull request as `inputs.yaml`.

On the applying machine, in its Linux shell and with the credential (a read; nothing is changed):

```bash
cd kubernetes/infra/relay-agent-firewall
cp terraform.tfvars.example terraform.tfvars      # then fill in the endpoint and the token
tofu init                                         # the first time: it writes .terraform.lock.hcl. COMMIT IT
tofu init -lockfile=readonly                      # every later time: fails if the lock would change
tofu version    > s21b-plan.txt                   # the OpenTofu version and the provider version in use
tofu providers >> s21b-plan.txt                   # the constraint and the provider the lock resolved
tofu validate
bash ./tofu.sh plan -var-file=generated/firewall.tfvars.json -var allow_datacenter_enable=false -out=tfplan
tofu show -no-color tfplan >> s21b-plan.txt       # attach to the pull request
```

`.terraform.lock.hcl` is not in the draft: making it needs the registry. This module pins
`~> 0.127`, the same constraint as `kubernetes/infra/relay-agent-sdn`, which the same operator
identity applies; a test holds the two equal. CI validates this module in the `relay-agent-sdn`
workflow (`scripts/relay_agent_firewall.py check`, then `tofu fmt -check`,
`tofu init -backend=false -lockfile=readonly` and `tofu validate`), and **that job fails until both
modules' lock files are committed**. State in the pull request which provider version the lock
resolved; `s21b-plan.txt` begins with it. `just relay-agent-firewall-check` runs the offline part
locally.

The plan must show **11 to add, 0 to change, 0 to destroy**: five IP sets, one security group, one
rules resource, three node firewalls and one cluster firewall. In it:

- `proxmox_virtual_environment_cluster_firewall.datacenter` has `enabled = false` and the three
  policies `"ACCEPT"`;
- each `proxmox_virtual_environment_node_firewall.host` has `nf_conntrack_allow_invalid = true` and
  `nftables = false`.

If `tofu validate` or the plan refuses an attribute name, stop and fix the module in the pull
request. Do not work around it with `-target`. `tfplan` and `s21b-plan.txt` are not committed.

## Apply

Each step has its read-back. Do not go on until the read-back is as written.

### 0. Baseline

On each host. Keep the output: steps 4 and 5 compare with it.

```bash
pve-firewall status                      # Status: disabled/running
ls -la /etc/pve/firewall/                # empty
ls /etc/pve/nodes/*/host.fw 2>&1         # No such file
pvecm status | grep -E 'Quorate|Total votes|Expected votes'      # Quorate: Yes, 3 votes
iptables-save | grep -c PVEFW            # 0
ipset list -n | grep -c PVEFW            # 0
sysctl -n net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max
timeout 10 stat -f /mnt/pve/qnap-nfs >/dev/null && echo nfs-ok   # nfs-ok
iscsiadm -m session 2>&1                 # as in the inventory
```

From the operator's machine, read-only: etcd is 3/3 and healthy
(`kubernetes/infra/_out/talosctl-1142.exe -n 192.168.0.41 etcd status`), and `https://<host>:8006`
and port 22 answer on each host.

### 1. Arm the dead-man timer on every host

A local transient timer. It needs no quorum and no network, and it does not edit `/etc/pve`, which is
read-only when quorum is lost. In this stage it should never fire: it is there in case the apply
turns something on that the plan did not show.

On each host. The first line clears a unit of the same name left by an earlier run that fired or
failed, which would make `systemd-run` refuse the name; the second removes the marker of an earlier
firing; the third arms the timer and says so loudly if it could not:

```bash
systemctl reset-failed relay-agent-fw-deadman.timer relay-agent-fw-deadman.service 2>/dev/null
rm -f /var/lib/relay-agent-fw-deadman.fired
systemd-run --unit=relay-agent-fw-deadman --on-active=10min --timer-property=AccuracySec=1s \
  --description="pve-firewall stop unless cancelled (relay-agent-firewall)" \
  /bin/sh -c 'date -u +%Y-%m-%dT%H:%M:%SZ > /var/lib/relay-agent-fw-deadman.fired; exec /usr/sbin/pve-firewall stop' \
  || echo 'NOT ARMED: STOP'
```

When the timer fires it writes the time to `/var/lib/relay-agent-fw-deadman.fired` (a local file,
not `/etc/pve`) and then runs `pve-firewall stop`. The journal of `relay-agent-fw-deadman.service`
records the run as well.

Read-back, on each host:

```bash
systemctl is-active relay-agent-fw-deadman.timer                 # active
systemctl list-timers relay-agent-fw-deadman.timer --no-pager    # one line, about 9 min left
systemctl cat relay-agent-fw-deadman.service | grep ExecStart    # ends with: exec /usr/sbin/pve-firewall stop
ls /var/lib/relay-agent-fw-deadman.fired 2>&1                    # No such file or directory
```

**Stop if any host printed `NOT ARMED: STOP`, if `is-active` is not `active`, or if `ExecStart` does
not show `pve-firewall stop`.** Do not go to step 2. Cancel the timers already armed on the other
hosts (step 5 has the command) and find out why: `systemctl status relay-agent-fw-deadman.timer
relay-agent-fw-deadman.service`.

All three must show the timer active before step 2. If the remaining steps will take longer than the
time left, stop the timer and arm it again (step 5 has the command); never apply with it unarmed.

S21c arms its timer with these same lines and this same read-back. There the timer is what stands
between an enable that cuts a host off and a host nobody can reach.

### 2. Apply the saved plan

Only the plan that was attached to the pull request, made from the merged commit. If the checkout has
moved since, make the plan again and compare it with the attached one first.

```bash
bash kubernetes/infra/relay-agent-firewall/tofu.sh apply tfplan
```

Read-back: `Apply complete! Resources: 11 added, 0 changed, 0 destroyed.` If it fails part way, go to
step 3 anyway, then to [Rollback](#rollback).

### 3. The firewall is still off

On each host, at once:

```bash
pve-firewall status                      # Status: disabled/running
iptables-save | grep -c PVEFW            # 0, as in the baseline
ipset list -n | grep -c PVEFW            # 0
nft list tables                          # as in the baseline
```

If any host reads `enabled/...`, or a `PVEFW` chain exists: run `pve-firewall stop` on that host now,
do not wait for the timer, and go to [Rollback](#rollback).

### 4. What was written

On one host (`/etc/pve` is the same on all three):

```bash
sed -n '/^\[OPTIONS\]/,/^\[/p' /etc/pve/firewall/cluster.fw
#   enable: 0   policy_in: ACCEPT   policy_out: ACCEPT   policy_forward: ACCEPT
for n in ai-node1 ai-node2 ai-node3; do echo "== $n"; cat /etc/pve/nodes/$n/host.fw; done
#   on each: nf_conntrack_allow_invalid: 1 and nftables: 0
pvesh get /cluster/firewall/groups/relay-agent-egress --output-format json
pvesh get /cluster/firewall/ipset/agent-public-v4 --output-format json
pve-firewall compile 2>&1 | tee /root/s21b-compile.txt     # no error and no warning line
```

The hash, from the operator's machine. Nothing is copied to a host:

```bash
python scripts/node-ssh.py 192.168.0.2 "cat /etc/pve/firewall/cluster.fw" > cluster.fw.read
python scripts/relay_agent_firewall.py hash --cluster-fw cluster.fw.read \
  --expect "$(cat kubernetes/infra/relay-agent-firewall/generated/relay-agent-egress.sha256)"
```

It must print the committed hash and exit 0. If it prints `MISMATCH` or `REFUSED`, the configuration
on the host is not what was reviewed, or Proxmox wrote it in a form the parser does not read. Either
way: keep `cluster.fw.read`, compare it with `generated/relay-agent-egress.cluster.fw`, and fix the
compiler or the module in a pull request. **Never edit the committed hash to match a host.** D14 is
not armed against a hash that has not matched once here.

Then the drift check, which proves the provider reads back what it wrote:

```bash
bash kubernetes/infra/relay-agent-firewall/tofu.sh plan -var-file=generated/firewall.tfvars.json \
  -var allow_datacenter_enable=false
#   No changes.
```

### 5. Health, then cancel the timers

On each host, compare with the baseline: `pvecm status` quorate with 3 votes; NFS answers; the iSCSI
sessions are as before; the conntrack count is of the same order. etcd is 3/3. 8006 and 22 answer.

Then, on each host:

```bash
systemctl stop relay-agent-fw-deadman.timer
systemctl is-active relay-agent-fw-deadman.timer                             # inactive
systemctl list-timers --all --no-pager | grep -c relay-agent-fw-deadman      # 0
journalctl -u relay-agent-fw-deadman.service --no-pager | tail -n 3          # no start: it never fired
ls /var/lib/relay-agent-fw-deadman.fired 2>&1                                # No such file or directory
pve-firewall status                                                          # Status: disabled/running
```

### 6. Record

Add to the pull request, as a comment: the baseline, the read-backs of steps 1 and 3 to 5 for each
host, `s21b-compile.txt`, `cluster.fw.read`, the hash line and the "No changes" plan. S21c starts
from this record.

## If a timer fired

`cat /var/lib/relay-agent-fw-deadman.fired` on that host prints the time it fired, and
`journalctl -u relay-agent-fw-deadman.service` has the run. Record both.

The service on that host is stopped: `pve-firewall status` reads `disabled/stopped`. Nothing is
filtered. Before starting the service again or rebooting the host, either of which would start the
firewall if it were enabled:

1. Read `sed -n '/^\[OPTIONS\]/,/^\[/p' /etc/pve/firewall/cluster.fw`. `enable` must be 0. If it is
   not, set it to 0 **in code** (`stage.json` is already 0; find out what wrote 1) and apply, or with
   quorum `pvesh set /cluster/firewall/options --enable 0`.
2. Only then `systemctl start pve-firewall`, and read `pve-firewall status`: `disabled/running`.

## Rollback

While `enable` is 0 the configuration is inert, so the first choice is to leave it and fix forward in
a pull request. To remove it:

1. No agent VM exists and no template names the group. After S18b a template carries
   `relay-agent-egress`; from then on this rollback is not available, and a change is a pull request.
2. Arm the timers as in step 1 of Apply.
3. `bash kubernetes/infra/relay-agent-firewall/tofu.sh destroy -var-file=generated/firewall.tfvars.json -var allow_datacenter_enable=false`
4. Read-back on one host: `pve-firewall status` reads `disabled/running`;
   `cat /etc/pve/firewall/cluster.fw` has no `[group relay-agent-egress]`, no IP set and no rule, and
   `enable` is absent or 0. Then that the node firewalls are gone too, and that nothing was left in
   the kernel, **on each host**:

   ```bash
   ls /etc/pve/nodes/*/host.fw 2>&1         # No such file, or a file with no option this module set
   for n in ai-node1 ai-node2 ai-node3; do pvesh get /nodes/$n/firewall/options --output-format json; done
   #   no nf_conntrack_allow_invalid and no nftables key: the defaults
   pve-firewall status                      # Status: disabled/running
   iptables-save | grep -c PVEFW            # 0
   ipset list -n | grep -c PVEFW            # 0
   ```

   A `host.fw` that still holds `nf_conntrack_allow_invalid` or `nftables` after the destroy is a
   finding: the provider did not remove what it wrote. Record the file, and remove the two options
   with a pull request to the module, not by hand.
5. Health as in step 5 of Apply, then cancel the timers.

If the API is not usable and the cluster is quorate, and only because step 0 recorded that the
directory was empty before this stage: `rm /etc/pve/firewall/cluster.fw` and
`rm /etc/pve/nodes/*/host.fw`, read `pve-firewall status`, then remove the module's local state file
so that the next plan starts from nothing. This is a last resort, with the owner at a console.

If a host is unreachable at any point: `pve-firewall stop` from its console. It works without quorum.

## What the next stages take from this one

- **S18b:** the template attaches the group by the name `relay-agent-egress` (output
  `security_group`).
- **S21c:** flips `datacenter.enable` in `stage.json`. The compiler refuses that today, on purpose:
  S21c extends `S21B_STAGE` handling in `scripts/relay_agent_firewall.py` in its own pull request and
  sets `-var allow_datacenter_enable=true` only inside its window. Its rollback ends with "`enable` 0
  in code", which is this file.
- **S21d:** `policy_in` is a datacenter option, not a per-host one. Switching one host at a time
  needs a mechanism that this stage does not provide: a final `IN DROP` rule in that host's
  `host.fw`, or the host `enable` used the other way round. S21d chooses. The `management` set
  excludes every Kubernetes node address; whatever those nodes fetch from the hosts today (metrics
  scrapes, for example) shows up in S21d's week of logging and is added as a rule there.
- **D14:** pins `generated/relay-agent-egress.sha256` and runs
  `relay_agent_firewall.py hash --cluster-fw /etc/pve/firewall/cluster.fw --expect <hash>` on the
  host. The `hash` command uses the Python standard library only, opens no connection, and exits 1
  when it cannot read either section. The D14 role copies the script; a change to the group is then a
  change to the hash and to the role in one pull request.

## Choices made in this draft

- **A module beside S20b's, not inside it.** Its own state and lock. A firewall plan never plans the
  SDN zone, and the two can be rolled back apart.
- **`agent-public-v4` is `0.0.0.0/1` and `128.0.0.0/1`, not `0.0.0.0/0`.** The plan words it as
  "`0.0.0.0/0` with `nomatch` entries". An IP set of type `hash:net` cannot hold a /0 (general
  knowledge of ipset). The two halves are the same addresses.
- **Port 53 to anything but a VNet gateway is dropped by its own rule**, before the internet allow.
  Without it the internet allow would admit public resolvers, and the committed policy says port 53
  goes to the resolvers only.
- **Port 25 is dropped on tcp and udp.** The committed policy has ports with no protocol.
- **The group ends in its own drop**, logged. The result does not rest on the VM's `policy_out`.
- **The internet allow names `+dc/agent-public-v4`**, with the scope, so a set of the same name at
  another level cannot stand in for it. The hash treats the unscoped form as a different rule.
- **Kubernetes node addresses are `nomatch` entries of `management` and of `cluster-links`.** The plan
  admits them "for 8006 only", and they sit inside the /23. The corosync rings and the migration may use
  the LAN as well, so both sets carry the entries. The hosts' own addresses are not among them. A node
  as a storage peer is refused.
- **No set holds a CIDR twice.** Proxmox refuses the second entry in the middle of the apply. A
  corosync network that is already a management network is written once, and so is a migration network
  that is a corosync network too. The compiler refuses any repetition that is left.
- **The NAS is admitted on every port, both ways.** A missed port there stops etcd; the peer list is
  the control.
- **`host.fw` has `enable: 1`.** The plan's enable is cluster-wide with every policy ACCEPT, and
  `nf_conntrack_allow_invalid` only means something on a host whose firewall is on. The operator's
  note of 2026-12-25 described another order (`enable: 0` in each `host.fw` first); the finalized
  plan did not adopt it. The owner may still prefer it for S21c: it is one value in `stage.json`.

## What is not proved

- The provider's resource and attribute names against a binary. `tofu validate` after `tofu init` is
  the proof, before the plan.
- That provider `~> 0.127` (the repository's pin) behaves as the documentation of 0.125.1 (the version
  the plan records on the estate) describes.
- That the certificate of the endpoint's host names its LAN address. The first plan is the proof, for that
  host only: if it does not, the plan stops before the token is sent.
- The privileges the operator credential needs.
- That Proxmox accepts `-dest ::/0`, a group name of 18 characters, and `+dc/` scope in a group rule
  on 9.2.2. The API refuses a rule it cannot parse, so step 2 of Apply is the first proof.
- The exact text Proxmox writes to `cluster.fw`, and so whether the hash matches at the first try.
  Step 4 of Apply is the proof.
- What `pve-firewall compile` prints while `enable` is 0. It may print an empty rule set, in which
  case it proves only that the files parse. The group is compiled into iptables rules only when the
  firewall is on and a NIC carries the group: S21c and S22.
- That `nomatch` entries and the two /1 halves compile to the intended ipset. S25a's negative rows
  are the behavioural proof.
- That writing `enable: 0` and the host options changes nothing on a running host. Step 3 of Apply
  is the proof, under the timer.
- One cluster group holds port 53 to all three gateways. Another host's gateway on port 53 is the
  outer filter's row (S20e, its hard-deny rule for private addresses): S25a measures it there.
