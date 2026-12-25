# Runbook: the independent deadline stop for Relay agent VMs

Status: **DRAFT, nothing applied.** No command on this page has been run against the estate. The
script's logic is tested offline (`scripts/tests/test_relay_agent_vm_deadline_stop.py`); what
`pvesh` and `qm` really answer on the estate's Proxmox VE 9.2.x is not, and
[What is not proved](#what-is-not-proved) lists every such point.

This is stage S35 of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A3 "Lifetime, three layers" and section D). An
agent VM has a deadline, written in its marker. Three things enforce it:

1. the Relay VM agent stops the VM at the deadline. It needs the agent process and a valid Proxmox
   token;
2. the VM's credentials expire at the deadline;
3. **this page**: a timer on the Proxmox host stops the VM at the deadline plus a grace. It needs
   neither the Kubernetes cluster, nor the agent, nor the token, nor any network.

Installing it is owner decision **O16**. If the owner declines, "unbounded lifetime during a
cluster outage" is recorded as an accepted deviation in the plan's S27 and this role stays off.

Every step here is an operator act. Nothing is run by an agent session.

## What it does

`relay-agent-vm-deadline-stop.timer` runs `/usr/local/sbin/relay-agent-vm-deadline-stop` as root
every 60 seconds. One run:

1. lists the members of the agent pools with `pvesh` and keeps the QEMU VMs on this node;
2. reads each VM's configuration and parses the marker: the first line of the `description`, a JSON
   object with `"v":1` and a `deadline` (relay repository, `packages/vm-provider/marker.ts`). The
   Proxmox backend's second line, its journal, is not read;
3. if the deadline plus the grace has passed, reads the VM's status. Unless it is `stopped`, it
   runs `qm stop <vmid>` and reads the status back.

| It never | Why |
| --- | --- |
| starts, creates, deletes or reconfigures a VM | The only mutation in the script is `qm stop` |
| touches a VM outside the configured pools, a container, a template, or a VM on another node | Scope is pool membership on this node |
| stops a VM that has no valid marker | It reports it instead; see below |
| reads a token or opens a connection | It uses `pvesh` and `qm` on the host, as root |

A stop here is a hard stop, like the agent's deadline stop: the deadline is the end of the drain,
not its start.

**A VM without a valid marker.** A VM in an agent pool whose description has no readable deadline is
logged at warning priority on every run while it is not stopped, and counted in
`relay_agent_vm_deadline_stop_unmarked_running_vms`. It is not stopped: the script acts only on a
deadline it can read. A workspace holder VM (stopped, no marker) is counted in `unmarked_vms` and is
not logged.

## What it is not

- **Not a defence against a stolen provider token.** The token's role holds `VM.Config.Options`, so
  its holder can rewrite a description and move the deadline, or remove the marker. This timer
  covers an agent that is absent, not one that is hostile.
- **Not independent of the host.** It needs `pve-cluster` (`/etc/pve`) on this node, the host's
  clock, and Python 3. If `/etc/pve` is not mounted, every run fails loudly and stops nothing.
- **Not a destroy.** A stopped VM keeps its disks and its VMID until the hub offers a destroy.

## What is where

| Thing | Where |
| --- | --- |
| The script | `ansible/roles/relay_agent_vm_deadline_stop/files/relay-agent-vm-deadline-stop.py` |
| The unit, the timer | `ansible/roles/relay_agent_vm_deadline_stop/templates/` |
| The settings and their reasons | `ansible/roles/relay_agent_vm_deadline_stop/defaults/main.yml` |
| The offline test | `scripts/tests/test_relay_agent_vm_deadline_stop.py` (runs in the `script-tests` workflow) |
| The pools | `tofu/relay-agent-vm.tf`, `docs/runbooks/relay-agent-vm-proxmox-identity.md` (S19) |
| The marker format | relay repository, `packages/vm-provider/marker.ts` and `packages/vm-provider-proxmox/marker.ts` |

## Decisions to record first

Record each one in `ansible/host_vars/ai-node3.yml`, in the pull request that turns the role on.
None is a secret.

| Variable | Decision | Who | Default in the draft |
| --- | --- | --- | --- |
| `relay_agent_vm_deadline_stop_enabled` | O16: install the host timer, or accept the deviation | Owner | `false` |
| `relay_agent_vm_deadline_stop_grace_s` | Seconds after the deadline before the host acts | Owner with the operator | `300` (proposed) |
| `relay_agent_vm_deadline_stop_interval_s` | How often the timer runs | Operator | `60` |
| `relay_agent_vm_deadline_stop_pools` | The pools it reads; must match S19's pool names | Operator | `relay-agent-vms`, `relay-agent-vms-test` |
| `relay_agent_vm_deadline_stop_ip_deny` | Keep `IPAddressDeny=any` on the unit after the proof | Operator, after step 3 | `false` |
| Which hosts | `ai-node3` only, or all three | Owner | `ai-node3` |

On the grace: the agent stops at the deadline itself, so the grace only has to cover the agent's own
stop and the clock difference between the agent and the host. A VM is stopped by the host at most
grace + interval + one stop timeout after its deadline.

On the hosts: agent VMs run on `ai-node3` only (`relay_agent_vm_node`). S19 found that the provider
token can create a diskless VM in its pool on another node. A timer on `ai-node1` and `ai-node2`
would stop such a VM at its deadline too. The draft leaves that to the owner.

## 0. Before anything: read the host

Read-only, on `ai-node3` as root (`python scripts/node-ssh.py 192.168.0.4 "<cmd>"`). The pools of
S19 must exist first.

```bash
pveversion
/usr/bin/python3 --version
# The pool's members. The script tries this form first ...
pvesh get /pools --poolid relay-agent-vms --output-format json
# ... and this one if the first has no "members" list. At least one must answer with members.
pvesh get /pools/relay-agent-vms --output-format json
# Does this qm know --overrule-shutdown?
qm help stop
# The clock. The stop decision is made on this host's clock.
timedatectl show -p NTPSynchronized -p TimeUSec
chronyc tracking
```

Record in the pull request which pool form answered, and whether `qm help stop` lists
`--overrule-shutdown`. If it does not, set `relay_agent_vm_deadline_stop_overrule_shutdown: false`
(the script would fall back by itself, at the cost of one failed call per stop).

Stop if neither pool form returns a `members` list in which each VM has `vmid`, `node` and `type`.
The script would fail every run. Take the real answer back to the script and its test.

## 1. Check the test passes

On the workstation, from the repository root:

```bash
python -m unittest discover -s scripts/tests -p "test_relay_agent_vm_deadline_stop.py" -v
```

The same test runs in the `script-tests` workflow on the pull request. Do not converge a host from
a branch whose run is red or missing.

## 2. First converge: report only

In `ansible/host_vars/ai-node3.yml`:

```yaml
relay_agent_vm_deadline_stop_enabled: true
relay_agent_vm_deadline_stop_dry_run: true
```

```bash
just relay-agent-vm-deadline-stop --limit ai-node3 --check --diff
just relay-agent-vm-deadline-stop --limit ai-node3
```

Then on the host:

```bash
systemctl list-timers relay-agent-vm-deadline-stop.timer
journalctl -u relay-agent-vm-deadline-stop.service -n 20 --no-pager
cat /var/lib/prometheus/node-exporter/relay_agent_vm_deadline_stop.prom
```

Expect one `checked N VM(s) on ai-node3: ...` line per minute with `0 error(s)`, the unit ending
with status 0, `relay_agent_vm_deadline_stop_run_ok 1` and `relay_agent_vm_deadline_stop_dry_run 1`.
A line that says `DRY RUN, not stopping` names a VM the armed timer would stop: account for each one
before going on.

A run that ends with status 1 is in `systemctl --failed`. Its `err` lines say which read failed.

## 3. The proof (the S35 success measure)

The plan asks for: a test VM with a past deadline is stopped with the cluster API unreachable and
the provider token revoked, recorded in `results/s35-host-stop.md` in the relay repository.

The timer uses neither the cluster API nor the token, so the proof shows two things: that the timer
stops the VM, and that it does so with no IP network at all.

1. Create a scratch VM in the **test** pool, as root. It needs no disk and no NIC, so it needs
   neither the template nor the agent bridge. Use a free VMID in the test sub-band of S19.

   ```bash
   qm create <vmid> --name relay-s35-scratch --pool relay-agent-vms-test --memory 256
   ```

2. Give it a marker with a deadline in the past. One line of JSON; only `v` and `deadline` are
   read. Use a deadline at least the grace in the past.

   ```bash
   qm set <vmid> --description '{"v":1,"deadline":"2027-01-01T00:00:00Z"}'
   qm start <vmid>
   qm status <vmid>          # status: running
   ```

3. Still in dry run, wait one minute and read the journal: it must name this VMID in a
   `DRY RUN, not stopping` line and no other VM. `qm status` must still say running.

4. Turn on the network denial and arm the timer. In `ansible/host_vars/ai-node3.yml`:

   ```yaml
   relay_agent_vm_deadline_stop_enabled: true
   relay_agent_vm_deadline_stop_dry_run: false
   relay_agent_vm_deadline_stop_ip_deny: true
   ```

   `qm stop <vmid>` first, converge (`just relay-agent-vm-deadline-stop --limit ai-node3`), then
   `qm start <vmid>` and note the time. Stopping it first keeps the converge from racing the proof.

5. Make the cluster API unreachable and the provider token unusable, in whatever way the window
   allows, and record which. Two honest options:
   - run this step inside the S37b window, in which the operator blocks the routes and revokes the
     test token anyway;
   - or record that the unit cannot use either: `systemctl show relay-agent-vm-deadline-stop.service
     -p Environment -p IPAddressDeny` shows no credential and `IPAddressDeny=0.0.0.0/0 ::/0`, and the
     test `NoCredentialNoNetwork` pins that the script opens no connection and reads no file.

6. Within grace + interval the journal must show `stopping.` and then
   `vmid <vmid> (pool relay-agent-vms-test): stopped at the deadline by the host`, and
   `qm status <vmid>` must say stopped.

7. Record in `results/s35-host-stop.md` (relay repository): `pveversion`, the commit of this
   repository, the unit's `systemctl show` line from step 5, the journal lines of steps 3 and 6 with
   their times, the `qm status` before and after, how the API and the token were made unusable, and
   the answers of step 0.

8. Remove the scratch VM: `qm destroy <vmid>`.

9. Decide whether `relay_agent_vm_deadline_stop_ip_deny` stays `true`. It passed the proof, so it is
   the tighter setting. Remove the `dry_run` line. Merge the host_vars change.

If step 6 fails with the denial on and passes with it off, `pvesh` or `qm` needs IP on this host.
Record that, leave the denial off, and say in the results file that "no network" is then shown by
the script's source and not by the kernel.

## 4. Monitoring

The script writes `relay_agent_vm_deadline_stop.prom` into node_exporter's textfile directory on
every run, and the role writes `relay_agent_vm_deadline_stop_enabled 1`.

| Metric | Meaning |
| --- | --- |
| `relay_agent_vm_deadline_stop_last_run_timestamp_seconds` | When the last run ended. Stale = the timer is dead |
| `relay_agent_vm_deadline_stop_run_ok` | 0 = a read or a stop failed in the last run |
| `relay_agent_vm_deadline_stop_dry_run` | 1 = the timer only reports |
| `relay_agent_vm_deadline_stop_stop_failures` | Stops that failed in the last run |
| `relay_agent_vm_deadline_stop_unmarked_running_vms` | Pool VMs with no valid marker that are not stopped |
| `relay_agent_vm_deadline_stop_expired_vms`, `_stopped_vms`, `_would_stop_vms`, `_vms`, `_unmarked_vms`, `_errors`, `_grace_seconds` | Counts of the last run |

`stopped_vms` is a gauge of the last run only: the next run, a minute later, sets it back to 0. The
record of a stop is the journal (`journalctl -u relay-agent-vm-deadline-stop.service -p warning`).

**No alert rule is in this draft.** The rules belong in
`kubernetes/apps/infrastructure/monitoring/`, and Prometheus runs in the cluster, so an alert cannot
fire in the outage this timer exists for. Useful rules for normal times, for a later change: the
timestamp older than 10 minutes while `relay_agent_vm_deadline_stop_enabled` is 1; `run_ok` 0 for 10
minutes; `dry_run` 1 for more than a day; `unmarked_running_vms` above 0; and any stop by the host,
which means the agent missed a deadline.

## 5. When the host stopped a VM

A stop by the host means layer 1 did not work. Look for the cause before anything else: the agent's
log, the token (`pveum user token permissions`), the cluster.

The hub is not told by the host. It learns it from the agent's next observation, which reports the
VM stopped; the plan's S33 turns an unsolicited stop at the deadline into an operator-visible
decision.

## 6. Switching it off

For a maintenance window on one host, without a converge:

```bash
systemctl stop relay-agent-vm-deadline-stop.timer     # until the next boot or converge
```

For good: set `relay_agent_vm_deadline_stop_enabled: false` (or remove the line) and converge. The
role removes the timer, the unit, the script and both metrics files. Record the deviation in S27.

## What is not proved

Nothing below has been checked on the estate. Step 0 and step 3 are where each is checked.

- That `pvesh get /pools --poolid <pool>` or `pvesh get /pools/<pool>` returns a `members` list
  whose entries carry `vmid`, `node` and `type` on 9.2.x. The script accepts either form.
- That `pvesh get /nodes/<node>/qemu/<vmid>/config` returns the description with its line feed
  decoded, so the first line is the marker. The test feeds it that form.
- That `status` in `.../status/current` is exactly `stopped` for a stopped VM.
- That `qm stop` has `--overrule-shutdown` on the estate's version, and that it ends a pending
  `qm shutdown`.
- That `pvesh` and `qm stop` work with the Proxmox cluster out of quorum. The three hosts are one
  Proxmox cluster; if `ai-node3` is alone, `/etc/pve` is read-only. A stop should not need to write
  there, but this is from general knowledge. If it does not work, the timer fails loudly on every
  run and the VM keeps running: the gap is then "the Proxmox cluster has lost quorum", and it
  belongs in S27.
- That `pvesh` and `qm stop` work under `IPAddressDeny=any`. Off by default for that reason.
- That a VM with a lock (`backup`, `clone`, `migrate`) can be stopped. The script does not pass
  `--skiplock`; a locked VM is a failed stop, retried every run.
- The marker fixtures in the test were produced by the relay encoder on 2026-12-25, before S9a was
  merged. If the marker format changes (a new `v`, a renamed `deadline`, the marker no longer on
  the first line), this script stops recognising it and reports every VM as unmarked. The script
  and its fixtures must change with the format, in the same release window.
- The host's clock. A clock that is ahead stops a VM early; one that is behind stops it late. The
  script does not check synchronisation, because an outage may be the reason NTP is unreachable.
- Stop time. The run is sequential: each expired VM costs up to the stop timeout. With one agent
  per segment today that is one VM.
