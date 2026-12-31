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

Delta stage D14 gives the same timer a second duty, the filter-layer guard: it stops the agent
pool's VMs when a filter layer is off. It is a separate switch, off by default, and has its own
section: [The filter-layer guard](#the-filter-layer-guard-d14).

Creating a release tag is the owner's act. The proof is a Job's. No step of this page is a command on a
host; the reads under [When the guard tripped](#when-the-guard-tripped) are for an incident.

**How a setting reaches a host.** Each Proxmox host converges itself: its pull timer verifies a signed
release tag and runs `ansible/relay-agent-host.yml` on that host
([relay-agent-host-pull.md](relay-agent-host-pull.md)). So every change below is the same two
acts: merge the pull request that changes `ansible/host_vars/<node>.yml`, and create a release tag on
`main`. Once the tag is signed, the host applies it on a run of its timer (every five minutes); a
release that also changes the host's network waits for its notice first. No recipe and no other play
applies this role, and nobody runs Ansible against a host. That is also the answer to **OA1** (where
the Ansible host applies run): on the host itself.

## What it does

`relay-agent-vm-deadline-stop.timer` runs `/usr/local/sbin/relay-agent-vm-deadline-stop` as root
every 60 seconds. One run:

1. lists the members of the agent pools with `pvesh` and keeps the QEMU VMs on this node;
2. reads each VM's configuration and parses the marker: the first line of the `description`, a JSON
   object with `"v":1` and a `deadline` (relay repository, `packages/vm-provider/marker.ts`). The
   Proxmox backend's second line, its journal, is not read;
3. if the deadline plus the grace has passed, reads the VM's status. Unless it is `stopped`, it
   reads the configuration once more, right before the stop, and runs `qm stop <vmid>` only when the marker has the
   uid that was judged and a deadline that is still past: a VM whose deadline was renewed meanwhile, or another VM under
   the same VMID, is left alone. Then it reads the status back;
4. takes the readings of [the filter-layer guard](#the-filter-layer-guard-d14), after the deadlines, so that no deadline
   waits for them.

**A read that fails is never a silent nothing.** A member list or a configuration that cannot be read, and a stored
reading of the guard that cannot be read or written, are logged at critical priority, end the run with 1 and
are tried again a minute later (a damaged stored reading is replaced by the new one, which is no failed run). The other
VMs are checked all the same.

| It never | Why |
| --- | --- |
| starts, creates, deletes or reconfigures a VM | The only mutation in the script is `qm stop` |
| touches a VM outside the configured pools, a container, a template, or a VM on another node | Scope is pool membership on this node |
| stops a VM that has no valid marker | It reports it instead; see below |
| reads a token or opens a connection | It uses `pvesh` and `qm` on the host, as root. The guard adds three read-only commands and one state file of its own |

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
| `relay_agent_host_deadline_stop_enabled` | Decided: the timer is on wherever the outer table is. The line reads the table's switch and needs no edit | Decided | follows `relay_agent_host_outer_filter_state` |
| `relay_agent_vm_deadline_stop_grace_s` | Seconds after the deadline before the host acts | Owner with the operator | `120` |
| `relay_agent_vm_deadline_stop_interval_s` | How often the timer runs | Operator | `60` |
| `relay_agent_vm_deadline_stop_pools` | The pools it reads: read from `pools` of `identity.yaml`, not typed | Decided | `relay-agent-vms`, `relay-agent-vms-build` |
| `relay_agent_vm_deadline_stop_ip_deny` | `IPAddressDeny=any` on the unit | Decided; the R1 gate proves it | `false` in the role, `true` in the host_vars of `ai-node3` |
| Which hosts | `ai-node3` only, or all three | Owner | `ai-node3` |

The switch is the host tier's variable, and its line is already in the host_vars of all three hosts. The
host playbook sets the role's own `relay_agent_vm_deadline_stop_enabled` from it, so a line with the
role's name in host_vars has **no effect**. The other settings are the role's and are written with
the role's names.

On the grace: the agent stops at the deadline itself, so the grace only has to cover the agent's own
stop and the clock difference between the agent and the host. That stop is a hard one like the host's, so the
grace takes no time from a guest. The agent looks every 30 seconds, asks again at every look, and reports the VM as
overdue at the third: two minutes are enough. On a healthy host a VM is stopped at most
grace + interval + one stop timeout after its deadline: four minutes. What comes on top on a host that is not:

- a stop that hangs or finds the VM locked is given up after 90 seconds (the stop timeout and half a minute) and tried
  again in the next run. The VMs after it in the list wait that long;
- the next run begins when this one has ended. The guard's readings take about a second, and up to five minutes for the
  check of the outer table on a host that hardly answers.

On the hosts: agent VMs run on `ai-node3` only (`node` in `identity.yaml`). S19 found that the provider
token can create a diskless VM in its pool on another node. A timer on `ai-node1` and `ai-node2`
would stop such a VM at its deadline too. The draft leaves that to the owner.

## Switching it on

**There is no step of its own.** The timer comes with the outer table, in the same pull request and the same release
tag, because its line in the host_vars of every host reads the table's switch:

```yaml
relay_agent_host_deadline_stop_enabled: "{{ relay_agent_host_outer_filter_state == 'present' }}"
```

`ansible/relay-agent-host.yml` refuses a host whose outer table is `present` while this is false. So there is no agent
network without the timer. The same release arms the guard on the table
([The filter-layer guard](#the-filter-layer-guard-d14)). Nothing is typed on a host.

**It is installed by the release's second converge.** In the first one the table is on trial, under its dead-man timer, and
its unit is not enabled at boot. The role then checks the table without asking for that, installs nothing and arms nothing.
The second converge, after the health check, asks for the enabled unit too, installs the timer and arms it. In between:

| The host | During the trial |
| --- | --- |
| had no table before | No timer, and no VM: the agent network does not exist before the table |
| had one, and the release changes it | The timer goes on with the old pin. It reads the table on trial as bad, so a VM that starts too early is stopped after two readings. None runs: the dead-man timer cannot be armed while one is attached |

The journal of `relay-agent-host-pull` says when the trial begins (`THE TABLE IS ON TRIAL`) and when it is over. A second
converge that fails says that no agent VM may start on the host, and the next run tries again.

The host converges on the tag and the timer runs a minute later. What a person used to read on the host first
is read by the timer itself, on every run, and a wrong answer is an alert:

| Was read by hand | Now |
| --- | --- |
| Which form of the pool answer the host gives | The script tries both. Neither with a `members` list: the run fails, `run_ok` 0 |
| Whether `qm stop` knows `--overrule-shutdown` | The script tries the plain form once when `qm` refuses the option |
| That the timer runs and ends well | `RelayAgentVmDeadlineStopNotRunning`, `RelayAgentVmDeadlineStopFailing` ([Monitoring](#monitoring)) |
| That the unit works with every IP address denied | The same two alerts, and the proof below |

`relay_agent_vm_deadline_stop_dry_run: true` makes the timer report and stop nothing. It is for a host whose pools
already hold VMs with a deadline when the timer comes. The first version has none, so it is not a step.

## The proof (the S35 success measure)

The plan asks for: a test VM with a past deadline is stopped with the cluster API unreachable and the
provider token revoked. **The R1 gate Job is that proof, and nobody creates a VM for it**
(`kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml`, step `deadline_stop`):

1. it creates a VM with the relay CLI and a deadline five minutes away, and starts it;
2. it sends nothing more and only reads the VM's state. No Relay VM agent runs in that stage, so nothing
   but the host's timer can stop the VM;
3. the step is `ok` only when the VM was still running at its deadline's start and is `stopped` within the
   grace, the timer's interval and one stop timeout after it. The Job waits that long
   (`gate.deadline_grace_seconds`; a test compares it with the role's defaults);
4. it destroys the VM and stores every step in ConfigMap `relay-agent-vm-gate-r1` (namespace `relay-agent-gate`).

"Without the API and the token" is a property of the unit, not of a moment: with
`relay_agent_vm_deadline_stop_ip_deny` the kernel refuses the unit every IP packet, the unit's environment
holds no credential, and `NoCredentialNoNetwork` in the test pins that the script opens no connection and
reads no file but its own state. So nobody blocks a route or revokes a token for this proof.

The gate's stored record is the content of `results/s35-host-stop.md` in the relay repository; the pull
request that closes R1 there copies it.

If `deadline_stop` fails and `RelayAgentVmDeadlineStopFailing` fires with it, `pvesh` or `qm` needs IP on this
host. Then one pull request sets `ip_deny` to `false`, a new `runs.gate` runs the gate again, and the record says
that "no network" is shown by the script's source and not by the kernel.

## Monitoring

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

The guard's metrics and its two alert rules are in
[The filter-layer guard](#the-filter-layer-guard-d14).

Three rules, in `kubernetes/apps/infrastructure/monitoring/relay-agent-vm-guard-rules.yaml`:

- `RelayAgentVmDeadlineStopNotRunning` (critical): the role is on and no run ended in the last ten minutes, or
  none ever did;
- `RelayAgentVmDeadlineStopFailing` (critical): a read or a stop failed on every run for ten minutes;
- `RelayAgentVmDeadlineStopMissing` (critical): the agents' packet-filter table is reported as loaded on the host and the
  role of the deadline stop is not on, for 30 minutes.

Prometheus runs in the cluster, so none can fire in the outage this timer exists for: they say in
normal times that the timer would work then. `unmarked_running_vms` has no rule. The Jobs give the build VM and the
test VM a deadline too, before each start ([relay-agent-jobs.md](relay-agent-jobs.md), "Who watches a VM"), so a VM
without one was started by something else.

## When the host stopped a VM

A stop by the host means layer 1 did not work. Look for the cause before anything else: the agent's
log, the token (`pveum user token permissions`), the cluster.

The hub is not told by the host. It learns it from the agent's next observation, which reports the
VM stopped; the plan's S33 turns an unsolicited stop at the deadline into an operator-visible
decision.

## Switching it off

It goes with the outer table: `relay_agent_host_outer_filter_state: absent` and a release tag. The host then
removes the timer, the unit, the script, both metrics files, the guard's hash script and its state.
Record the deviation in S27. Switching off the guard alone is in its own section.

## The filter-layer guard (D14)

Status: **DRAFT, nothing applied**, like the rest of this page. Plan section A5 ("Outer layer") and
delta stage D14. Every NIC rule, the security group and the VNet are `pve-firewall`, and its
rollback is `pve-firewall stop`: one mechanism that fails open. The guard is the answer to that. It
is also the only runtime check of the group's content, because the provider credential cannot read
the group.

### What it does

Each run of the timer also takes one reading of every condition that is on. There are four, and **each has a
switch of its own**, because the first version has one filter layer, the outer table: with the datacenter firewall
off the other three are bad by design.

| Condition | Bad when | Read with |
| --- | --- | --- |
| `outer_table` | the outer nftables table of S20e is missing, differs from its rendered file, or its unit is not enabled | `relay-agent-outer-filter check --require-enabled --sha256 <pinned>` |
| `pve_firewall` | `pve-firewall status` is not `Status: enabled/running` (with or without `(pending changes)`) | `pve-firewall status` |
| `vm_firewall` | a running VM of a guard pool has a NIC without `firewall=1`, or its VM-level firewall is not enabled | the VM's configuration and `pvesh get /nodes/<node>/qemu/<vmid>/firewall/options` |
| `cluster_fw` | the `relay-agent-egress` group and the `agent-public-v4` set in `cluster.fw` do not hash to what S21b commits | `python3 -I relay_agent_firewall.py hash --cluster-fw /etc/pve/firewall/cluster.fw` |

A condition that cannot be read is bad. A VM with no NIC is not a finding; a stopped VM and a
template are not read.

**One bad reading stops nothing.** When the same armed condition is bad on two consecutive readings, the
guard stops every VM of the guard pools on this node that is not known to be stopped, whatever its deadline or marker, and
does so again on every run until a reading is good. That includes a VM whose configuration or status cannot be read.
Two readings are consecutive when they are at least `relay_agent_vm_deadline_stop_guard_min_gap_s` (20) apart and no more
than `_max_gap_s` (300) passed between the end of the one run and the beginning of the next. A run
sooner than the minimum is dropped: a converge that restarts the timer, or `systemctl start` by
hand, cannot be the second reading. Stops that hang for minutes do not count as a gap. With the 60 s timer a layer that
stays off stops the VMs between 60 and 120 s after it went off, plus the stop itself.
A deadline stop that hangs comes on top: the reading of its run waits behind it, and a run that follows at once can then
read too soon after it. Its bad reading is dropped too, and the run a minute later is the one that counts.

**What it cannot stop, it names.** When the member list of a guard pool cannot be read, no VM of that pool is touched,
because the program never stops a VM whose membership it does not know. The journal then has a line `NOT COMPLETE` at
critical priority with the pool, and with each VM whose stop failed.

The last reading is in `/var/lib/relay-agent-vm-deadline-stop/guard-state.json`, with the time of the last trip. It is
written before the first stop and after each. If it cannot be written the run fails loudly and the guard cannot trip.

The guard does not start a VM again and does not repair a layer.

### The four switches and the three modes

| Switch | In the first version | Later |
| --- | --- | --- |
| `relay_agent_vm_deadline_stop_guard_outer_table` | `armed` on every host that has the table: the default reads the table's switch | the same |
| `relay_agent_vm_deadline_stop_guard_pve_firewall` | `off` | `report`, then `armed`, after S21c |
| `relay_agent_vm_deadline_stop_guard_vm_firewall` | `off`. The template carries the flag and the options, but they filter nothing yet | with `pve_firewall` |
| `relay_agent_vm_deadline_stop_guard_cluster_fw` | `off`. The file with its hash does not exist yet | after S21b is rendered (R3) |

| Mode | Reading | Stops |
| --- | --- | --- |
| `off` | none, and no `guard_condition_bad` series | none |
| `report` | taken, in the journal and the metrics | none: the line `GUARD TRIPPED` has `GUARD REPORT ONLY, it would stop` |
| `armed` | taken | every running VM of the guard pools on a trip: the line `GUARD TRIPPED` has `stopping`, and a line after the stops says what came of them |

`relay_agent_vm_deadline_stop_dry_run: true` also keeps an armed guard from stopping anything. The mode in the metrics is
still 2 then and the alerts of a trip still come; that nothing was stopped is said by the line `GUARD TRIPPED`, which has
`DRY RUN, it would stop`, and by `relay_agent_vm_deadline_stop_dry_run` 1.

### The pool list

`relay_agent_vm_deadline_stop_guard_pools` holds both pools: the agents' and the one with the build VM and the
test VM. They are all on the agent VNet, and none may run there without the table.
The fail-closed rows of S25a (R3) take a Proxmox layer from a test VM on purpose, and the guard must leave that VM
running: the pull request that adds those rows takes the build pool out of this list, and S25a's result records it.

### Before arming

For `outer_table` 1 and 2 are met by the release that loads the table; 3 is for the other conditions.

1. **S20e and S21b are rendered and committed.** The two pinned hashes are read at converge time
   from `ansible/roles/relay_agent_outer_filter/files/generated/relay-agent-outer.sha256` and
   `kubernetes/infra/relay-agent-firewall/generated/relay-agent-egress.sha256`. The first is
   committed. The second does not exist until the firewall's inventory is recorded in
   `kubernetes/infra/relay-agent-firewall/inputs.yaml` (R3). The role refuses a condition that is on without its file. A hash is never
   typed into host_vars: a change to the table or to the group changes the pin in the same pull
   request. For the table that is also one release, so the host gets both in one converge. The group
   is applied by another tier: release its new pin in the same window or the guard trips.
   In a release that changes the table the host loads the new table first, and the timer's unit gets the new pin in the
   second converge, when the table has passed its trial. When the release ends in between, or the dead-man timer
   removes the table, the pin and the table differ, and the guard stops the VMs after two readings. That is meant:
   the table is then not one that anybody has found good.
2. **S20e is converged on this host** (`relay_agent_host_outer_filter_state: present`). The guard reads
   the outer table with `/usr/local/sbin/relay-agent-outer-filter`; the role refuses without it.
3. **S21c is done: the Proxmox firewall is enabled.** Until then `pve-firewall status` is not
   `enabled/running` by design, and with `pve_firewall` armed the guard would stop every agent VM two minutes after
   the converge. The role reads each host-level condition that is to be armed before it installs the unit and
   stops with `NOT ARMED` if one is bad. It does not read the per-VM condition: `report` does.

### Rollout

`outer_table` has no rollout: it is armed with the table. For the other three, once S21c is done, each step is a
host_vars change of one host in a pull request, and one release tag.

1. `report`:

   ```yaml
   relay_agent_vm_deadline_stop_guard_pve_firewall: report
   relay_agent_vm_deadline_stop_guard_vm_firewall: report
   relay_agent_vm_deadline_stop_guard_cluster_fw: report
   ```

   The readings are the metric `relay_agent_vm_deadline_stop_guard_condition_bad`, one series per condition that is
   on. A bad one fires `RelayAgentVmGuardConditionBad` and stops nothing. The same one bad on two
   readings in a row also fires `RelayAgentVmGuardTripped`, which is critical, until an hour after the last trip: a trip
   in `report` counts for that rule. It stops nothing either; the line `GUARD TRIPPED` has `GUARD REPORT ONLY`.

2. With every series at 0 for a day with agent VMs running, the same three lines with `armed`.

   A converge that ends with `NOT ARMED` did not arm the guard: a condition named in the metric above is bad.
   The release does not count as applied, and the timer tries it again on every run, so the guard arms by itself once the layer reads good. If that is not wanted,
   release `report` again. Only a release that also changed the host's network is not tried again
   (`blocked`): that one needs a newer tag.

3. S21e (the reboot proof) checks that the timer is active.

### The D14 success measure

The plan asks for one drill for each of the four conditions: a layer is taken off a host, and a secretless test
VM is stopped. The draft had a person do that with `pve-firewall stop`, `nft delete table`, `qm set` and an edit in
the Proxmox UI. **Those steps are removed and nothing on this page asks for them.** What shows the same, part by part:

| Part of a drill | Shown by |
| --- | --- |
| Each condition, bad twice in a row, stops the pool's running VMs, and bad once does not | `scripts/tests/test_relay_agent_vm_deadline_stop.py`, every condition |
| The four readings are right on the real host with every layer on | `report` for a day: the metric above, all four at 0 |
| The guard's stop works on the real host | The R1 gate: the guard and the deadline use the same `qm stop` and the same read-back |
| A layer that is really off reads bad on the real host, and the VM is stopped | `outer_table`: R0's drill, in which the host's own watch takes the table away and the Job measures the seconds ([relay-agent-outer-filter.md](relay-agent-outer-filter.md#the-drill)). **Not shown** for the other three |

The last row is open for three. For the Proxmox conditions it belongs to the gate of the stage that enables the Proxmox
firewall (R3), as rows that break a layer for the test VM alone; that gate is not written. Until it is, S21c does not
count D14 as proved, and those three are not armed on the strength of this table. `outer_table` is armed before its
drill has run, because it is the only watch over the only layer: a guard that wrongly stops a VM is the safe mistake.

### Metrics and alerts

| Metric | Meaning |
| --- | --- |
| `relay_agent_vm_deadline_stop_guard_mode{condition=...}` | 0 off, 1 report, 2 armed |
| `relay_agent_vm_deadline_stop_guard_condition_bad{condition=...}` | 1 when that condition was bad in the last reading; no series for one that is off |
| `relay_agent_vm_deadline_stop_guard_tripped` | 1 when the last run saw two consecutive bad readings |
| `relay_agent_vm_deadline_stop_guard_last_trip_timestamp_seconds` | When it last tripped; 0 if never. Kept in the state file |
| `relay_agent_vm_deadline_stop_guard_running_vms`, `_guard_stopped_vms`, `_guard_would_stop_vms` | Counts of the last run |

Two rules, in `kubernetes/apps/infrastructure/monitoring/relay-agent-vm-guard-rules.yaml`, with
fixtures beside them:

- `RelayAgentVmGuardTripped` (critical): a trip within the last hour;
- `RelayAgentVmGuardConditionBad` (warning): one condition bad for 3 minutes.

Prometheus runs in the cluster, so neither fires while the cluster is down. The record that needs
nothing but the host is the journal: `journalctl -u relay-agent-vm-deadline-stop.service -p crit`.
That journal line is host-local unless the host's journal is shipped (`journal_ship`).

### When the guard tripped

1. Do not start an agent VM on that host. The guard would stop it again within a minute, and until
   the cause is known the VM would run with a filter layer off.
2. `journalctl -u relay-agent-vm-deadline-stop.service -p crit -n 5` names the condition and what
   was read, whether the guard was armed, and in a line `NOT COMPLETE` each VM that it could not stop and each pool
   that could not be read. That every VM it found running is stopped is a line of its own, at warning priority:
   `guard: each of the N VM(s) found running ... is stopped`. When the guard was armed and neither line is there, the run is
   still at work or was ended in the middle of its stops, and VMs may be running. With `DRY RUN, it would stop` in the first
   line an armed guard stopped nothing, and every VM it found is still running.
3. Look at the layer: `pve-firewall status`; `relay-agent-outer-filter check --require-enabled`;
   the group and the set in `/etc/pve/firewall/cluster.fw` against
   `python scripts/relay_agent_firewall.py expected`; the named VM's `qm config` and
   `pvesh get /nodes/<node>/qemu/<vmid>/firewall/options`.
4. A changed group or table that nobody in the team changed is a security event, not a drift to
   converge away. Keep the journal and the file before restoring.
5. Restore the layer by its own runbook. Wait for `guard: every reading is good again`.
6. The hub is not told by the host. It learns of the stop from the agent's next observation.

A trip with no cause found (every layer reads good by hand) goes to the plan as a finding: S54
requires zero guard stops in 72 hours.

### Switching the guard off

For a planned change to a layer (an edit of the group, a new render of the table, the S21c
rollback), set the switch of that condition to `report` and create a release tag first. The deadline
stop goes on. With all four `off` the stored reading is removed too.

## What is not proved

Nothing below has been checked on the estate. The timer's first runs and the R1 gate are where each is.

- That `pvesh get /pools --poolid <pool>` or `pvesh get /pools/<pool>` returns a `members` list
  whose entries carry `vmid`, `node` and `type` on 9.2.x. The script accepts either form.
- That `pvesh get /nodes/<node>/qemu/<vmid>/config` returns the description with its line feed
  decoded, so the first line is the marker. The test feeds it that form. It is asked with `--current 1`, because the
  API answers it with the pending changes applied otherwise (read in the API's own schema).
- **About a second between the last look and the stop.** The marker is read again right before each `qm stop`, and `qm`
  takes the VM's lock after that. A deadline that is renewed in between is not seen, and the VM is stopped once.
- That `status` in `.../status/current` is exactly `stopped` for a stopped VM.
- That `qm stop` has `--overrule-shutdown` on the estate's version, and that it ends a pending
  `qm shutdown`.
- That `pvesh` and `qm stop` work with the Proxmox cluster out of quorum. The three hosts are one
  Proxmox cluster; if `ai-node3` is alone, `/etc/pve` is read-only. A stop should not need to write
  there, but this is from general knowledge. If it does not work, the timer fails loudly on every
  run and the VM keeps running: the gap is then "the Proxmox cluster has lost quorum", and it
  belongs in S27.
- That `pvesh`, `qm stop` and the outer table's check work under `IPAddressDeny=any`. Off in the role for that
  reason; `ai-node3` has it on, and the R1 gate is where it shows.
- That a VM with a lock (`backup`, `clone`, `migrate`) can be stopped. The script does not pass
  `--skiplock`; a locked VM is a failed stop, retried every run.
- The marker fixtures in the test were produced by the relay encoder on 2026-12-25, before S9a was
  merged. If the marker format changes (a new `v`, a renamed `deadline`, the marker no longer on
  the first line), this script stops recognising it and reports every VM as unmarked. The script
  and its fixtures must change with the format, in the same release window.
- The host's clock. A clock that is ahead stops a VM early; one that is behind stops it late. The
  script does not check synchronisation, because an outage may be the reason NTP is unreachable.
- Stop time. The run is sequential: each expired VM costs up to the stop timeout, and 90 seconds when its stop hangs.
  With one agent per segment today that is one VM. The unit is ended after 15 minutes, and every run begins with the same
  VM: with ten VMs whose stops all hang, what comes after them (another VM, the guard's readings) is not reached for as
  long as that lasts. `RelayAgentVmDeadlineStopNotRunning` fires then.

For the guard (D14), none of this has been checked on the estate either:

- The exact text of `pve-firewall status` on 9.2.x. The script accepts `Status: enabled/running`
  and the same with ` (pending changes)`; any other text is a bad reading. If the real text
  differs, `report` shows a permanent `pve_firewall` finding and the role refuses to arm.
- That `pvesh get /nodes/<node>/qemu/<vmid>/firewall/options` answers an object whose `enable` is
  `1` for an enabled VM firewall, and that `firewall=1` appears as its own comma-separated part of
  `netN` in the configuration `pvesh` returns.
- That `pve-firewall status` reads `enabled/running` throughout a normal rule reload, and for how
  long it does not during a package upgrade. Two readings 60 s apart is the plan's answer; if an
  upgrade keeps the service down for longer than that, the guard stops the agents. S54 measures it.
- That `relay-agent-outer-filter check --require-enabled --sha256` passes on a healthy host on
  every run, including while `pve-firewall` reloads. It was drafted in S20e and has not run there.
- That `scripts/relay_agent_firewall.py hash` reads the estate's real `cluster.fw` and returns the
  committed hash once S21b is applied: the Proxmox API may write a rule in another spelling than
  the script's canonical form expects. The role's check before arming is where that shows.
- That `/usr/bin/python3 -I` on the host runs that script (it needs Python 3.9 or later and the
  standard library only; the offline test runs it the same way on the workstation's Python).
- That the unit's `StateDirectory=` and the guard's three commands work under `IPAddressDeny=any`.
- The alert rules against real series. Their fixtures pass in `promtool`.
- A VM in a guard pool on another node is not read by this host's timer. The guard is per host;
  install it on every host that can run a pool VM (the "Which hosts" decision above).
- A VM that is started between two runs with a bad NIC runs for up to two intervals before it is
  stopped. The guard bounds the exposure; it does not prevent it.
