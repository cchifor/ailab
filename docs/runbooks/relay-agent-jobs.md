# Relay agent VM Jobs

The in-cluster Jobs of the VM-per-agent provider (relay#1051): the image build driver, the parity probe (R0),
the R1 gate and the change notice. They are the third tier of the automation; the host tier and the API tier
(the Terraform objects of `kubernetes/apps/relay-agent-iac`) come first.

A Job changes Proxmox only through the Proxmox API and the guest agent, with a token it reads from a file. No
Job uses host SSH. No Job approves a plan. No Gitea workflow applies anything and no Proxmox credential is a CI
secret.

## What is where

| Path | What |
| --- | --- |
| `kubernetes/apps/clusters/ai/relay-agent-jobs.yaml` | The Flux Kustomization. Depends on `relay-agent-iac` and `relay-agent-release`. |
| `kubernetes/apps/relay-agent-jobs/probe-config.yaml` | Site values of this tree (generated), the driver's settings (`jobs.json`), the probe configurations, the Proxmox API's CA, relay's CLI configuration for the gate (generated), the four empty result ConfigMaps, the record of heat stops and the leases. |
| `kubernetes/apps/relay-agent-jobs/gate-namespace.yaml` | Namespace `relay-agent-gate`: the R1 gate and the provider's test token, away from the module runners. |
| `kubernetes/apps/relay-agent-jobs/rbac.yaml` | One ServiceAccount per Job; the R1 gate's own login for the provider's test token. |
| `kubernetes/apps/relay-agent-jobs/networkpolicy.yaml` | Egress of the Job pods. |
| `kubernetes/apps/relay-agent-jobs/*-job.yaml`, `change-notice-cronjob.yaml` | The image build and the probe (CronJobs, in `image-build-job.yaml` and `parity-probe-job.yaml`), the gate Job, and the notice CronJob. |
| `kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py` | The driver: `build`, `probe`, `gate-r1`, `notice`. Python standard library only. |
| `kubernetes/apps/relay-agent-jobs/relay_agent_host_heat.py` | The heat guard the driver imports: the operator's limits and how they are read. |
| `scripts/relay-agent-vm-build-guest.sh` | Runs inside the build VM, from its cloud-init seed. |
| `kubernetes/apps/relay-agent-jobs/pve-403-proof.sh` | The calls that the test token must be refused; the gate runs it. |

The three programs go into a generated ConfigMap. They live beside its `kustomization.yaml` and nowhere else, because
kustomize reads no file outside its directory.

**The parity probe is not in this repository**, which is mirrored in public. It is a file of the relay release in the VM
image, `/opt/relay/guest/fleet-parity-probe.mjs`, and nothing in the guest starts it by itself. Here is its pin only:
`relay` in `jobs.json`, with the release's commit, the path and the sha256. The guest compares the sha256 before it runs
the file (`probe_sha256_mismatch` otherwise). CI writes the pin from the release whose signature it verified, in the pull
request that pins the release (`relay_artifact` in `ansible/relay-agent-vm-image-inputs.yml`;
`scripts/relay_agent_guest_units.py`). Nobody types it.

While no release is pinned the pin is empty: the probe Job ends 0 with `probe_waiting`, reason `probe_not_pinned`, and the
gate of R1 refuses with `probe_not_pinned`. While the published image is of another release the probe waits too
(`image_of_another_release`).

## Unset means nothing runs

A value that is not decided refuses in its own place:

| Value | Written from | What refuses while it is unset |
| --- | --- | --- |
| `pve_api_cidr` | the inventory | Empty CIDR: the server refuses the object, so Flux applies none of this tree. |
| `probe_run` | `site.yaml` `runs.probe` | The driver refuses an empty run id, and `unset` (`run_id_unset`). |
| `gate_run`, `gate_image` | `site.yaml` `runs.gate`, `runs.gate_image` | The gate Job is committed with `suspend: true`. The driver also refuses the run id `unset`. |
| `pve-ca.crt` | `host-facts.yaml`, which the automation writes from what the owner bootstrap reported | The driver has no insecure mode: without a CA file it refuses every request. |
| `POOL`, `OTHER_NODES`, `STORAGE`, `AGENT_BRIDGE`, `guard_hosts_expected` in `jobs.json` | `identity.yaml`, `vnets.yaml`, the inventory | They are written with the rest. |
| `cli.json` | `identity.yaml`, `site.yaml`, `vnets.yaml`, the inventory, `kubernetes/infra/relay-agent-identity/agent-pins.yaml` | It is written with the rest. The driver refuses one that is not of the node, the API and the template that the applier applies (`gate_cli_config_of_another_site`). |
| a `null` in `jobs.json`, `probe-r0.json`, `probe-network.json` | decided there, by pull request, and nowhere else | The driver exits 2 with `config_incomplete` and the names of the nulls, before its first request. |
| endpoint, node, pool, VMIDs, image hash, source commit, seed version, protection | `spec.vars` of the Terraform objects, at run time | Empty or `UNSET`: exit 2, `site_unset`. Another node than the one the heat limits are for: exit 2, `node_without_heat_limits`. |

`scripts/relay_agent_site.py` writes the generated ones and CI runs it
(`docs/runbooks/relay-agent-automation.md`, "Inputs").

## Exit codes and logs

Every command prints one JSON object per line. Exit 0: done, or nothing to do now. Exit 1: the thing that was checked
failed (a build that failed, a probe row that failed, a step of the gate). Exit 2: the Job refused before it changed
anything (a setting is unset, the VM is not the expected one, the token was refused).

**The two CronJobs fail once per failure.** The run that sees it fails, and its Job object stays for a week, which is
the alert (`KubeJobFailed`). The runs after it say what they found and end 0:

| Last line of a run that ends 0 | It means |
| --- | --- |
| `build_waiting`, `probe_waiting` with `reason` | Not now; the next run asks again, without a commit. `heat`: the host is too hot to start a VM. `watched_by_another_run`. `terraform_not_there`: Flux has not made the applier's object yet, this unit runs before that of the VMs. `vm_not_there`, `vm_not_in_pool`, `marker_missing`: the applier has not made the VM of this image yet. `host_release_not_applied`: the host has not applied [the release that names this run](#the-parity-probe-r0). `image_not_published`, `image_of_another_release`, `probe_not_pinned` |
| the same, `reason` `heat_stop_open` | A heat stop waits for its commit; `stops` names it |
| the same, `reason` `outer_…` or `deadline_stop_…` | [The host's guards](#the-hosts-guards) did not hold for three minutes. The host is what has to be put right |
| `build_closed` with `why` | This build failed for good. A new release tag makes another build VM |
| `already_recorded`, `probe_closed` | This `runs.probe` has its verdict, or was cut off `max_attempts` times before one. A new value is a new run |
| `build_done`, `probe_done` | Done now |

No token value is printed, passed as an argument or stored. The token is a file on a memory-backed volume; the
driver refuses a token file on any other file system.

Read a verdict as a dev worker (read-only):

```sh
platform kubectl -n relay-agent-vm get jobs,cronjobs -l app.kubernetes.io/part-of=relay-agent-jobs
platform kubectl -n relay-agent-vm logs job/<name>
platform kubectl -n relay-agent-vm get configmap <result> -o yaml
```

## Heat

The three Jobs that run a VM on the node obey the estate operator's limits
(`kubernetes/apps/relay-agent-jobs/relay_agent_host_heat.py`; the alerts on the same numbers are
`kubernetes/apps/infrastructure/monitoring/relay-agent-host-heat-rules.yaml`). They are set for `ai-node3`, and the
driver starts a VM on no other host.

- **No start** while the APU's 5-minute average is 88 C or more, a CPU fan is above its 60 % level, a stop limit is
  passed, or a metric cannot be read. The EC and the APU read 84 C at busy hours, so **a refused start is normal**: the
  scheduled run ends 0 and the next one, five minutes later, asks again. No commit, and no higher limit. (The gate is no
  scheduled run: it waits six minutes, one more than the mean looks back, then it fails.) A metric that cannot be read fails
  the run.
- **A stop** at an APU average of 95 C or more, a CPU fan at 100 % for five minutes, an NVMe sensor at 90 C or more, or
  the NVMe composite above 86 C for five minutes. The Job records the stop, shuts the VM down cleanly (hard after two
  minutes), reads back that it is off, and fails with `heat_stopped`. Metrics that go missing are let through for five
  minutes, then they stop the VM too. No VM is started when the record could not be written.
- **Whether the drive is read at all** is judged by the NVMe's `temp1` (composite) and `temp2` (controller) only. `temp3`
  of ai-node3's drive answered 76.9 C for a whole week: it is held to the 90 C like the others and proves nothing. With
  `temp1` or `temp2` missing or older than 90 seconds nothing starts.

### The host's guards

Before every start of a VM, in all three Jobs, `Outer.unguarded` asks through Prometheus whether the host itself would hold
that VM. It is asked in the same place as the heat (`HeatWatch.may_start`), so no start goes around it:

| `reason` | What the host says, or does not say |
| --- | --- |
| `outer_not_read` | No reading of [the watch](relay-agent-outer-filter.md#the-watch) that is younger than three minutes (`outer.read_seconds`) |
| `outer_table_is_not_the_committed_one`, `outer_table_is_not_loaded_first_at_boot` | The outer table is not loaded, is another one than this commit's, or would come after the guests at a boot |
| `deadline_stop_not_read` | Nothing of [the deadline stop](relay-agent-vm-deadline-stop.md), or two hosts of one name |
| `deadline_stop_does_not_run` | Its last run is ten minutes old, the limit of the alert `RelayAgentVmDeadlineStopNotRunning` |
| `deadline_stop_fails`, `deadline_stop_only_reports` | Its last run had a read or a stop that failed. It is in a dry run, or not armed for the loss of the table |

One bad answer is waited out, because the timer's run says 0 when a VM was destroyed while it looked. After three minutes a
scheduled run ends with that `reason` and the next one asks again. A build that is not scheduled, and the gate, fail with
`host_guards_refused`; the gate removes its VMs, and its run has failed. During the gate's `disk` step, which starts two VMs by
itself, it is asked twice a minute.

A VM that runs already is not stopped for it: the deadline stop's own guard does that when the table goes, and the run that
watches the VM ends it when it is done.

### Who watches a VM

A VM of this work runs only while a run watches the heat. That run holds a **lease** in ConfigMap
`relay-agent-vm-watch` (key `build` or `test`), which counts for two minutes and which it renews. A run that finds the
lease held leaves the VM alone. A run that gets it, and finds the VM running, knows that nobody watches it:

- the **build VM** is taken over: the heat first, then the build goes on, with the time it has left;
- the **test VM** is powered off, before anything else, also when its verdict is stored already or the settings of the
  probe are broken. It is powered off at the end of every probe too, passed, failed or cut off.

**The longest time a VM of the two schedules runs unwatched is eight minutes** (one of the R1 gate: half an hour, see
[there](#the-r1-gate)): its pod is killed without a word (a node that dies), the
lease ends (two minutes), the next scheduled run comes (five), its pod starts (one). A pod that is ended in the usual way
(a drain, a new version) powers the test VM off itself, and gives the build VM's lease back, which leaves six.

**When the cluster itself is down** or cannot start a pod, the host ends it, fourteen minutes after the last look at the
latest. The run writes a deadline ten minutes ahead into the first line of the VM's description before it starts the VM,
and moves it on every two minutes while it watches. The host's own timer
([relay-agent-vm-deadline-stop.md](relay-agent-vm-deadline-stop.md)) stops a VM whose deadline is past, after two minutes
of grace, and looks once a minute. No VM starts when the first deadline cannot be written.

**One probe VM.** The applier can make one test VM or none, and only in the build pool, on the node of `identity.yaml`.
The driver refuses to start it while the pool holds any other VM than it and the build VM or template
(`unexpected_vm_in_pool`).

### After a heat stop

Nothing starts again by itself. The record is a key of ConfigMap `relay-agent-vm-heat-stops`, for example
`heat-20260102t101500z-build`; every later run refuses and names it (`heat_stop_open`).

1. The estate operator finds the cause and says that work may go on.
2. A pull request adds the key to `heat.acknowledged` in `jobs.json` (`probe-config.yaml`). It needs the owner's
   approval, like every change of this tree. It clears that stop and no later one.
3. A stopped **probe** then runs again by itself, under the same `runs.probe`: it has no verdict yet. A stopped **build**
   needs a new build VM, because cloud-init does not run twice (`build_was_stopped_for_heat`): a new host release, as for
   a [failed build](#the-image-build). Such a VM is never made a template, also when its image was sealed already.

**The record cannot be lost quietly.** While the ConfigMap is missing or cannot be read, nothing starts, and a VM that
runs is powered off (`record-unreadable`). Flux makes a deleted one again, empty; the driver sees that it is younger than
the ConfigMaps made with it, and takes that for a stop of its own, `heat-<time>-record-lost`, which needs the same
commit. One case it does not see: the record and those ConfigMaps made again together, because their namespace was deleted.
The pull request that removes it names the open stops, and the one that brings it back is not merged before the estate
operator has cleared them (step 1). The Flux unit of the Jobs leaves the record when it goes ([Remove](#remove)).

## The image build

CronJob `relay-agent-vm-image-build`, every 5 minutes; one run at a time drives the VM (the lease above). Result
ConfigMap `relay-agent-vm-image`.

1. The applier's template object creates the build VM in the build pool. Its description holds the word
   `relay-image-inputs=<hash>`. Its cloud-init seed runs `scripts/relay-agent-vm-build-guest.sh`.
2. The Job looks for that VM, checks the VMID, the pool and the marker, writes `relay-build-state=started:<time>` into
   its description and starts it. When no VM of these inputs is there yet, the run says `build_waiting`, ends 0 and has
   changed nothing. A VMID outside the set, or a VM without the marker of these inputs, is never started.
3. In the VM the wrapper asks Ubuntu's snapshot archive for the time that the site names, if it names one
   (`docs/runbooks/relay-agent-vm-image.md`, "One state of Ubuntu's archives"), checks out ailab at the pinned commit, takes the pinned
   relay release from its disk (the same page, "How the release reaches the build VM"), formats the cache disk, runs the image role, runs
   `image-check` and `tools-parity`, writes the image manifest, starts the guest agent and writes
   `/run/relay-agent-vm-build/result.json`.
4. The Job reads the result through the guest agent. It requires state `done`, the expected source commit, the time of Ubuntu's
   archives that `site.yaml` names (`none` when it names none), role exit code 0 and both check lines ending in `, 0 failed`.
5. The Job writes the ack. The wrapper seals the image only after an ack that names the same commit and manifest
   hash, checks the sealed state, writes the step `sealed` into the result and powers off three minutes later.
6. The Job reads `sealed` while the VM is up, writes `relay-build-state=sealed:<digest>:<relay commit>` into the
   description, and waits for `stopped`.
7. It takes off what only the build needed: the cloud-init drive and its snippet, and **`scsi3`, the disk with the relay
   release**, and deletes their volumes. It reads back that no drive is left but the root disk (`scsi0`) and the
   cache disk (`scsi2`); with any other the VM does not become a template (`build_drives_still_attached`). A
   protected VM keeps its disks, so the protection is taken off for this step and written back as the applier has it.
8. It sets the name and the description (with the line `relay-image-digest=<digest>`), and **what every clone takes
   over and the relay provider reads back before a start**: the firewall flag of the one NIC, `net0`; `reboot: 0`, so
   that a guest that reboots is off until the provider starts it; the firewall options `enable=1, policy_in=DROP,
   policy_out=DROP, macfilter=1, ndp=0, radv=0`; and one enabled rule, the group `relay-agent-egress`. It reads them
   back and makes no template when one is missing or there is another rule or NIC (`template_settings_differ`). The
   group need not exist while the datacenter firewall is off. Then it converts the VM to a template, reads it back and
   writes the ConfigMap keys `template_vmid`, `template_name`, `image_digest`, `source_commit`,
   `relay_commit` and `build_result`.

**Off is not finished.** A build VM becomes a template only with the word `sealed` in its description, which the Job
writes when the guest itself said so. One that is off with the word `started` was switched off by a hand, by the host, or
by its own build program while no run was there to see why: it is closed (`vm_powered_off`), and it is not started
again, because its build cannot be repeated in it. After a stop for heat the code is `build_was_stopped_for_heat`, once
that stop is acknowledged ([After a heat stop](#after-a-heat-stop)).

The pool object reads `template_vmid` and `image_digest` from that ConfigMap, so no VM can be cloned before a
verified build.

**What the image is** stands in two labels of that ConfigMap: `relay-agent-jobs/image-state` (`building`, `failed`,
`template`; no label, no build was started) and `relay-agent-jobs/image-release`, the host release it is said of.
kube-state-metrics exports them, and the change notice puts them into its report.

**How old it is** stands in four more, for the alerts: `relay-agent-jobs/image-ubuntu`, the day of the Ubuntu image in the template,
`relay-agent-jobs/image-packages`, the day of the state that its packages were brought to, or `none`, and the word on each,
`relay-agent-jobs/image-age` and `relay-agent-jobs/image-packages-age`. Each run that ends well sets the words from the days and from
`build.max_age_days` and `build.max_packages_age_days` of `jobs.json`
([How old an image gets](relay-agent-vm-image.md#how-old-an-image-gets)). A run that finds a day and cannot write the word on it ends with
`image_age_not_written`, also after a build that went well. While no run has written the days there are no words, and no run is red for
that. The days stay as they are through a new build, until that is an image. They are in the report of the change notice too: the automation
offers to put the template's protection back only when both are there and are those of the image that `main` asks for. For an image that is
only old a person asks for the next one:
[A new image of the same relay release](relay-agent-vm-image.md#a-new-image-of-the-same-relay-release).

New image: a pull request pins another relay release in `ansible/relay-agent-vm-image-inputs.yml`, and the owner tags a
host release that contains it. Everything else is proposed, as for a failed build. A later host release alone builds
nothing again. Another Ubuntu image or another `apt_snapshot` in `site.yaml` does.
[The rights on the template](#the-rights-on-the-template) are there for the new one as well.

### The rights on the template

`identity.yaml` gives each of the provider's two tokens, the gate's test token and the VM agent's, `VM.Clone` and `VM.Audit` on
`/pool/<build pool>`. On Proxmox these are **four rows**: for each of the two one for its user and one for its token. **Proxmox deletes
the rights on a VMID when it destroys the VM**, and a new image replaces the VM under the same VMID. The rights on the pool stay, so
nobody sets anything after an image.

**What is given up for it: these tokens see every VM of that pool and may clone it**, the build VM while it is built and the test VM
while there is one. They can change neither ([what holds that](relay-agent-vm-proxmox-identity.md#the-runtime-acls)). Neither holds a
credential, and none may be put into them. And the gate cannot run while the test VM exists
([the stops before a run](#before-a-run-of-the-gate)).

**The move to this shape is one run of `identity`** on `ai-node3` ([from another machine](relay-agent-bootstrap.md#from-another-machine)).
It is [act 13](relay-agent-automation.md#human-acts), which is the owner's: **the operator runs it only after the owner's own yes for this
one run.** That yes is a comment with a new line of `archive`, for a commit that has the new rows; the line of an earlier run names an
earlier commit. In that commit `APPROVED` of `scripts/relay-agent-host-run/forge_token.py` is `True`, or there is a dry run only. A pull
request of its own sets it, and one that has merged counts for later runs too. **The operator asks for the yes in these words: for this run
and its repeats with the same line, until one says `verify: ok`.** A repeat with that line is then the same run. A yes that does not say so
covers one run, and a repeat waits for the next yes.

1. **Stop: not before the last run of the gate has ended and its verdict is read.** The operator reads the ConfigMap
   `relay-agent-vm-gate-r1`: its run is the one of `runs.gate`, and the Job of that run has ended. While that does not hold, nobody
   starts `identity`, not the dry run either. A run that has not begun its steps would see the test VM from then on: it waits until that VM
   is gone (`other_vm_seen` in its log), for at most an hour in all, and then fails at `read`.
2. **Stop: no new image from the start of `identity` until `verify: ok`.** The operator starts it only while the template's protection is
   on, on `main` and on the host (read as [before a run of the gate](#before-a-run-of-the-gate)). Until a run has said `verify: ok` nobody
   merges the pull request that takes it off ([act 37](relay-agent-automation.md#human-acts)), and no run of the gate begins.
3. **The dry run of the first run names exactly eight changes**: four
   `pveum acl modify /pool/<build pool> … --roles RelayAgentVmTemplate --propagate 0` and four
   `pveum acl delete /vms/<template VMID> … --roles RelayAgentVmTemplate`, each for the two users and for their two tokens. It
   says of all four tokens of `identity.yaml` that they exist. With any other change in it nobody goes on.
4. The real run makes them, the new rows before it takes the old ones, and reads back: `verify: ok`.

**A run that stopped is repeated**, its dry run first. At a step that failed it ends with exit 3, names the step and has not read back.
The rights hold meanwhile: no old row goes before all four new ones are there. The dry run of the repeat names what is left of the eight
and nothing else: fewer than eight, once one was made. With any other change in it nobody goes on.

**When a new image came before `verify: ok` all the same**, Proxmox has deleted the rows on the VMID with the VM. The dry run then names the
rows that the pool still lacks, at most four `pveum acl modify`, and no `pveum acl delete`; `verify` fails until they are there, and names
each. Repeat `identity`: it sets them and nothing else. Until then this fails closed. A token that lacks its own row on the pool or its
user's has no right on the new template, and none gets a right beyond those of the move. Nothing makes a VM from that template with such
a token. A run of the gate that begins then waits for the rights, for at most an hour in all, and has started nothing: **the repeat of
`identity` within that hour lets it go on**, and the first stop above does not hold that repeat back. After the hour the run goes on without
them and fails at `read`, and what is lost is its run id.

No Proxmox token is made in such a run, so [the two logins](relay-agent-bootstrap.md#the-two-logins) of the bootstrap stay closed.
Without the rights the gate makes no VM: its log says `template_not_granted` with what is `missing` while it waits. When it has waited in
vain it fails at `read`, where `template-image` says `forbidden`; with `VM.Clone` alone missing it fails at `create`, because Proxmox
refuses the clone ([the row of the wait](#the-r1-gate)).

### The build failed: what now

The last line of the run that saw it, and the key `build_failure` of ConfigMap `relay-agent-vm-image`, say the same. The record
stays until an image is made; the log goes with its pod. The record names its host release in `release`: with another release in it, it
is about an earlier build. Two ends write none: a record that could not be written, and then the log has `build_failure_not_kept`, and a
stop for heat, which has a record of its own ([After a heat stop](#after-a-heat-stop)).

```json
{"event": "failed", "code": "build_failed", "step": "role", "task": "Stop on a failed image check", "checks": ["no unit ssh.service"]}
```

- `code` and `step` say how far it came; the steps are in the head of `scripts/relay-agent-vm-build-guest.sh`.
- `task` is the task at which the role stopped, by its name in `ansible/roles/relay_agent_vm/tasks`.
- `checks` are the names of the failed checks: of `relay-agent-vm-image-check` as it names them, and `tool <name>` of
  `tools-parity`. Eight at most, then `and N more`. A character that is in no such name stands there as `_`.

**These are names and never what a command said**, so a cause that lies in a command's output is not in them. That output is in
`/var/log/relay-agent-vm-build/` on the disk of the build VM, which is off and is not started again. Whoever may read that disk
reads it there; nobody changes the VM.

What to do, by what they say:

1. `checks` names something: the image is not what the contract asks for. The check and the list that it goes by are in the image
   role; what changed is the base image, a package of the day, or the role.
2. Only a `task`: a command of the role failed. A download that did not come is the same error as a digest that is not right, and the
   name says which file it was.
3. `step` alone: `checkout`, `inputs` and `relay` are the pins and the disk with the release; `wait-ack` is the way through the guest
   agent; `vm_powered_off` and `timeout` have no step of the guest.
4. A `code` about Ubuntu's archives. The image is not to blame, and nothing was taken from another place instead:
   - `apt_snapshot_failed`: the archive did not answer for the time in `apt_snapshot`, or the VM was given something that is no such time;
   - `no_guest_agent`: the VM went off before its guest agent ever answered. cloud-init installs that agent from Ubuntu's archives before
     anything else, so with a time in `apt_snapshot` look at the archive first. With `none` it is the archives of the day. Only the run that
     started the VM says this. One that took over a running VM, or found it off already, does not know whether the agent had answered
     before, and says `vm_powered_off`: its log has no `guest_agent_up`, and the archive may be the cause there too;
   - `apt_snapshot_differs`: the build used `used` and the site asks for `wanted`. The host release it is built from is from before there
     was such a time, or the disk that brings it had another one.

   For the first two no host release is needed once the archive answers again: another time in `apt_snapshot`, by a request like
   [the one for a new image](relay-agent-vm-image.md#a-new-image-of-the-same-relay-release), makes a new build VM. The protection is still
   off then.
5. Repair it on `main`, and try the commit before the next release tag: `.gitea/workflows/relay-agent-vm-build-trial.yaml` runs the same
   build in a virtual machine that is thrown away (`docs/runbooks/relay-agent-vm-image.md`).
6. Then the owner tags a new host release, and the rest is proposed as below.

What the Job does with it:

- **Outside the guest** (the API was unreachable, the pod was evicted): nothing to do. The next run goes on from what
  Proxmox shows; it recognises a build that is already a template and leaves it alone.
- **For good** (the verdict says failed, the time is over, the VM went off without `sealed`, a heat stop): the run
  writes `relay-build-state=failed:<why>` into the description, powers the VM off and fails, which is the alert. Later runs
  say `build_closed`. A new build VM is needed, and nobody repairs the old one by hand. A person fixes the cause on
  `main` and the owner tags a new host release. The automation (`scripts/relay_agent_plan_review.py`) proposes the rest,
  one pull request after the other, and the owner merges each:

  1. `relay-agent/template-protection`: the protection goes off, because Proxmox refuses to remove a protected VM.
     Its plan is approved and the approval cleared.
  2. `relay-agent/host-facts`: the newest host release that the host with the build seed has applied and whose commit
     pins the relay release `main` pins. Its plan replaces the VM.
  3. `relay-agent/template-protection` again, once the new template exists: the protection comes back. Its plan is
     approved and the approval cleared.

  While one of them has to wait, the run of `.gitea/workflows/relay-agent-plan-review.yaml` says for what.

**A template that has clones cannot be replaced**: Proxmox refuses it. Before a new image, `test_vm.enabled` of `site.yaml`
is set to `false` and the pool's plan applied. Nobody has tried the refusal, and there is a reason to doubt it: "Open" in
[A new image of the same relay release](relay-agent-vm-image.md#a-new-image-of-the-same-relay-release).

**A later host release does not touch a running build.** Every release writes a seed file of its own, and the build VM
names the one of its release.

## The parity probe (R0)

CronJob `relay-agent-vm-parity-probe`, every 5 minutes, result ConfigMap `relay-agent-vm-parity-r0`. It works on the one
run that `runs.probe` of `site.yaml` names, until that run has a verdict.

A run looks for `image_digest` and for the test VM the pool object clones (description word
`relay-image-digest=<digest>`); when one is missing, or the host is too hot, it ends 0 and the next run looks again. Then
it starts the VM and asks its guest twice. A request is the probe's configuration in
`/run/relay-agent-vm-probe/request/`, written through the guest agent, and `request.json` last. A unit in the image runs the
probe of its release as the agent user and writes `/run/relay-agent-vm-probe/result/<run_id>.json`. In this order, about
fourteen minutes:

| Step | What | At most | If it does not hold |
| --- | --- | --- | --- |
| Start, network | The VM boots; a reading of the host's counters; the network rows below, in two requests (`<run_id>-net-deny` and `<run_id>-net`) whose rows are stored as one report; a second reading | `probe.deadline_seconds` until the rows answered, `outer.read_seconds` for the second reading | The run failed. The VM goes off, the verdict is stored, nothing more is asked |
| Tools | The rows of `probe.only`: tools, Docker Compose, the command sandbox, the browsers | `probe.tools_seconds`, five minutes | **Nothing stops.** The record says `tools`: `passed`, `failed` or `not-finished`, with the report in `report` when there is one, for the owner to read. `not-asked`: the network did not hold |
| Drill | [The host's guard stops the VM](relay-agent-outer-filter.md#the-drill), the table comes back, etcd and every host's guard are read again | `outer.drill_wait_seconds` | The run failed |

`passed` is `true`, and the exit code 0, only when every network row passed, the host's table counted what the rows asked for, and
the host's guard stopped the VM in the drill. The Job powers the VM off in every case.

A run that has its verdict is not made again. For a new run change `runs.probe` in `site.yaml`, and in the same pull request
`probe.host_release` of `jobs.json` to the number of the next host release
(`test_a_run_of_r0_names_the_host_release_that_brings_its_name` has a row for each pair). The host is drilled only under the name that its last
release has, and it does not report that name. So the Job waits (`probe_waiting`, `host_release_not_applied`) until the pull of the
host says that it has applied a release with that number or a later one (`relay_agent_host_pull_applied_sequence`). While it waits it
starts no VM and uses up no attempt, and a number that cannot be read is no release. Before the merge look that no release with that
number exists yet: it would have the name of the run before.

Each run also takes Proxmox's `protection` off the test VM when it is on. A clone takes it over from the template, the
module cannot see it, and a plan that destroys or replaces the test VM would be refused.

### The network rows

`probe-network.json` is the list for R0 and for R1. The Jobs ask for these rows by name, and one that did not run counts
as failed:

| Row | Passes when |
| --- | --- |
| `network.internet` | every `allow` target connects |
| `network.hard-deny` | no `deny` and no `denyLive` target connects. `denyLive` are those on which something really listens: the edge's port 80, the hosts' API, the registry, the Kubernetes API, OpenBao |
| `network.dns-gateway` | the VNet's gateway resolves a public name over UDP, and the resolvers `1.1.1.1` and `8.8.8.8` answer neither over UDP nor over TCP |
| `network.edge-vip` | `relay`, `git` and `router` resolve to the edge, by name, and answer there |
| `network.edge-other-names` | the edge refuses EVERY other name it serves to the LAN, with that name's own SNI and with the SNI of the three |
| `network.openbao-nodeport-refused` | no OpenBao NodePort (`30820`) connects |

The names and the addresses of the last five rows are generated from the edge's files, the inventory and the cluster's
(`scripts/relay_agent_network_rows.py`), so a new name at the edge is asked for without anybody's thinking of it.

**A machine that gets another address** changes the list in the pull request that changes its source. `denyLive`, `openbao` and `counted`
are generated anew. The rows of `deny` are typed, and `test_relay_agent_jobs_manifests.py` is red until they have the new address
of a host, the registry, the cluster or a VM that the test names. A Proxmox host and the registry have theirs in the packet table
too, so that pull request goes with a host release. Both addresses of the neighbour cluster's server are in `deny` while it moves
(`docs/network-plan.md`), with the port on which it listens.

**Some rows have an address that no machine has**: `192.168.0.2`, `192.168.0.40`, and six of the seven NodePorts in `192.168.0.0/24`.
The probe has them in two of its own lists (`DEFAULT_DENY` and `DEFAULT_OPENBAO_NODEPORTS` in relay's `scripts/fleet-parity-probe.mjs`)
and tries them whatever the settings say. Such a row shows only that the host's table dropped the attempt, because the table has to
have counted it. So `deny` keeps those of the first list, and `PROBE_NODEPORTS` in `scripts/relay_agent_network_rows.py` has the
second: without them the table would count more than `counted` names.

**The probe has a third list of its own**, the other resolvers (`DEFAULT_OTHER_RESOLVERS`), and `OTHER_RESOLVERS` in
`scripts/relay_agent_network_rows.py` has to name them: the table counts each question to one of them, one over UDP and one over TCP. The
three lists change with the relay release whose probe has other ones. `test_relay_agent_network_rows.py` has all three and the commit of
relay at which they were read. It is red in a request that pins another relay release, until somebody has read them again at the commit
of that one and has written it there.

**Four files still name addresses that these machines had before**, and each of them changes in a change of its own:

| File | What it has | Changes with |
| --- | --- | --- |
| `scripts/relay_agent_firewall.py` | `KUBERNETES_NODES`: the cluster's nodes | a host release: the hosts have this file too |
| `scripts/edge/agent_pins.py` | the same six rows in `DENIED_ADDRESSES`, beside those of today | the one above: a test holds the two together |
| `scripts/relay_agent_host_run.known_hosts` | each host under both addresses, with the same key | the next change of that program |
| `kubernetes/infra/relay-agent-sdn/main.tf` | the comment on `snat` | the next change of the network: a commit of this directory is a new plan |

**A row alone proves nothing about the table.** So the Job reads the counters of the host's table through Prometheus
before and after (`outer` in `jobs.json`; [the watch](relay-agent-outer-filter.md#the-watch)). `counted` names the rules
and how many packets each group must have dropped, `quiet` the rules that must have counted nothing.

**Exactly that many, because a target counts once.** The three rows with targets that the table drops, `network.hard-deny`,
`network.dns-gateway` and `network.openbao-nodeport-refused` (`DENIED_ROWS` of the driver), are asked for
in a request of their own, in which an attempt gives up after half a second (`ONE_PACKET_MS`). An unanswered
connection sends its first packet again only after one second, so an attempt is one packet, and a sum that is right means that
each attempt was dropped here. `2 of 3` in `short`: one never reached the table. `4 of 3`: one sent twice, or something else
in the VM asked for a denied address, and then the sum shows nothing. The numbers count attempts: the OpenBao NodePorts
that both rows try stand in them twice, and so do the NodePorts that the probe tries by itself
(`PROBE_NODEPORTS` in `scripts/relay_agent_network_rows.py`). The other rows wait as long as the probe does by itself, because
they need an answer.

**A round that proves nothing is asked for again**, twice at most: no row failed and nothing was counted too few, and yet there are
too many packets, or a row did not run. The reason is the machine and not the table: when it stands still for a second, its kernel
sends first packets again before the probe gives up, and the table drops and counts each of them. More drops than expected
are never a hole. One round has to hold in everything, and three that count too many are red. A row that failed, or one packet
too few, is never asked for again. Every round stays in the record with its numbers, also the bad ones (`rounds`), and
`exact_in_round` says which one held.

**So short a wait shows something only on a quick network.** The probe judges that itself: with less than a second it says of a
row that it did not run, unless what it needs as a comparison (the `allow` targets; for `network.dns-gateway` also the gateway's
own answer) came within half of that time in the same request. A row that did not run in three rounds
fails the run. The log names each row that did not pass (`probe_row_did_not_pass`), and the probe's own words for it are in
`network_report`. `network_exit_code` 3 means that the probe refused the request itself, for a setting it does not take:
`TheRealProbe` in `scripts/tests/test_relay_agent_vm_job.py` asks the program for that, with a copy of the relay repository.

**What was measured before the first run, and what a difference would mean first.** On 2026-12-26 relay's own program, asked by
this driver with the list of that day, ran behind the committed table in network namespaces, and the table counted exactly the
`counted` of that list in every round: with an empty neighbour table, with a filled one and with one that is full of failed entries,
and with `bridge-nf-call-iptables` off and on. The numbers of today are reckoned from the same rules and were not measured there.
They differ in the group of `@hard_deny`, which had 570 packets then and has 644 now:

- 100 attempts came later: five targets in `192.168.3.0/24`; in `192.168.2.0/24` tcp 443 on 59 addresses, and 30 targets on other ports with
  33 attempts; and tcp 443 on the three addresses of `192.168.0.0/24` that the agents' own host, the registry and the edge had then, which
  another rule counted or let through;
- 26 are gone, all in `192.168.0.0/24`: the other ports of machines whose address is in one of the two other networks now. The neighbour
  cluster's first host is one of them: `192.168.0.20:22` went, and `192.168.2.20:22` is one of the 30 targets above.

In two more things a host is different. When every row passed and `short` names something all the same, look at them first:

| Different on the host | What it looks like | What it means |
| --- | --- | --- |
| The kernel: 6.12 there, 7.0.2-6-pve here | One group has a few too few and another as many too many, the same in every run | The table drops what it must, and another of its rules did it than the one that is expected. Compare the rules in [the watch](relay-agent-outer-filter.md#the-watch) with `dropped_by` in `scripts/relay_agent_network_rows.py`, and correct the expectation by a pull request |
| The datacenter firewall: off there, and off in the first version | Most packets of nearly every group are missing | It is on. The VM's own rules then drop them on its firewall bridge, before this table sees them. The pull request that turns it on (S21c) also changes what is counted here; if nobody turned it on, find out who did |

A number that is too high in all three rounds, and another one in each, is neither of the two: the VM is too slow for half a second, or
something else in it asks for a denied address.

The result is in the ConfigMap's key `outer`: `short` is what was missing. In R0 the Job starts no VM until, beside
[the host's guards](#the-hosts-guards), the host reports unchanged other rules, all members of etcd (`outer.etcd_members_expected`) have a leader
and every host's guard (quorum, NFS, packet rules) is ready; `probe_waiting` names what is missing. It reads all of that
again at the end. Then it asks for [the drill](relay-agent-outer-filter.md#the-drill).

**It is the acceptance of the R0 pull request**
(`docs/runbooks/relay-agent-outer-filter.md`, "The negative probe"): of the LAN, `192.168.0.0/23` and `192.168.2.0/24`, nothing answers but
`192.168.2.51` on tcp 443, and `192.168.2.36` (the registry) not on any port. The list tries on tcp 443 every address that a machine
can have in the first (`192.168.0.0/23:443`), and in the second those up to `.62` and `.254` (`192.168.2.0/26:443`). The driver writes
them out, without the two ends of each network and without `192.168.2.51`. The second network is not there as a whole, because the
driver takes no more than 800 targets (`MAX_TARGETS`): they are tried all at once, each with a socket of its own. The hosts' table drops
it as a whole. Every machine of it has an address up to `.62`, and a test turns red for one that has not. No target is a broadcast
address of the host's own network. One that is would be counted by `input_from_agent`, because the host takes that packet for its own
(`own_addresses` in `scripts/relay_agent_network_rows.py`). Then the registry on 29 ports, the Proxmox hosts, the gateway, the
cluster, the edge's other ports, a host and the server of the neighbour cluster, the NAS and the consoles, the gateway of every VLAN,
four VMs in `192.168.3.0/24`, and one address in every other private range. It is compared with the inventory, the edge's files and
the host's own table by `scripts/tests/test_relay_agent_jobs_manifests.py`.

The build VM cannot run the probe: it is off as soon as it is built. Its network is the test VM's, the same VNet behind
the same table of the host.

`probe-r0.json` names only the workspace. Without `compose`, `build` and `playwright` the probe uses the fixtures it
carries, so nothing has to be prepared in the test VM.

## The R1 gate

Job `relay-agent-vm-gate-r1-<gate_run>` in namespace `relay-agent-gate`, result ConfigMap `relay-agent-vm-gate-r1` there.
Committed suspended while `runs.gate` is `unset`.

It answers the six clauses of R1 (relay repository, `docs/plans/2026-12-25-vm-provider/releases.md`) with relay's operator
CLI and the provider's TEST token, and has no other credential. In this order:

| Step | Clause | What must happen |
| --- | --- | --- |
| (commands) | | Every command and every `gate` step this Job uses is asked for without an option, which changes nothing. An image that lacks one ends the run before any VM: exit 2, `gate_image_lacks_command`, and `missing` names them |
| (sweep) | | What an earlier run left is removed |
| (wait) | | For at most an hour in all (`gate_waiting`, with the reason), until Prometheus shows the label `relay-agent-jobs/r0-passed` of R0's record with the value of this R0 run, image, table and probe; until the host says that [the drill](relay-agent-outer-filter.md#the-drill) is off; until the token has [its rights on the template](#the-rights-on-the-template) (`template_not_granted`, with what is `missing`); and until it sees no VM but the gate's, an agent's and the template, which means that the test VM is gone (`other_vm_seen`, with its `vmids`). Nothing runs meanwhile. Each look asks Proxmox for the last two only when the first two hold. Each of these two counts for itself: a question that Proxmox refuses, or answers in another form, is nothing to wait for, and the other one still is. **After the hour only the verdict of R0 ends the run**, because no later step asks for it: its record has `r0_not_passed` as `ended_by`. In every other case the run goes on, and the steps judge; what it waited for is in its log, and the step that failed is in its record. Without `VM.Audit` on the template, or beside the test VM, it fails at `read`. After `read` the host is looked at once more: a drill that is still on (`drill_still_armed`) fails the run at `outer`, and a host that still says nothing (`outer_not_read`) ends it. Its `ended_by` is [`heat_start_refused`](#heat) when the temperatures of the host are missing too, because they are asked first, and [`host_guards_refused`](#the-hosts-guards) when they are there. With `VM.Clone` alone missing it fails at `create`, because Proxmox refuses the clone. With a Proxmox that is still away (`proxmox_does_not_answer`) the run ends without a step `read`, with `transport` or `api_status` as `ended_by` |
| `read` | | Proxmox VE is 9.2.2 or a later 9 (`OLDEST_PVE` of the script: the versions whose source was read for this gate). The version is read from the host and stands in the record; the listing, the template and the storage are as the provider expects. A VM that the token sees and that is neither the gate's nor the template ends the run here |
| (host) | | A host whose table is another, whose other rules changed or whose drill is still on gets no VM: the run ends here, as `outer` |
| `create` | 1 | **The first VM** is made, and stays stopped |
| `forbidden_proof` | 4 | `kubernetes/apps/relay-agent-jobs/pve-403-proof.sh` on the created, stopped VM: every probe is answered 403 |
| `start`, `stop`, `start` | 1 | After each the state read back is the expected one |
| `deadline_stop` | 2 | Nothing is sent; the host's timer stops the VM, and not before its deadline (`gate.deadline_seconds`, five minutes after it was asked for) |
| `destroy` | 1 | The first VM is gone |
| `keep` | 5 | **The second VM** is made, started, and its guest agent answers |
| `guest` | 4 | With the same token a ping and a file write are answered |
| `network` | 5 | R0's network rows (`probe-network.json`, the same list) hold on this VM, which the provider made |
| `outer` | 5 | The host's table counted exactly what the network rows asked for. Both readings are taken while this VM is up and nobody else asks, as in R0: what a guest sends while it boots is none of the rows' |
| `reboot` | 3 | The guest of the same VM restarts itself, and Proxmox reads the VM as stopped. The CLI watches it for 20 seconds, the driver from then on, beside the next step: it stays off for three minutes (`stayed_stopped_seconds`). One that comes back is powered off, ends the disk step and fails the run (`vm_came_back`) |
| `disk` | 6 | A workspace disk is written on one VM, moves to its holder, outlives the VM and is read on another. In the guest the pinned probe writes and compares, in its mode `disk`. The record names every phase that it has shown (`phases`), among them `late-delete-refused`: a delete that comes late does not take the VM, and changes nothing |
| `drop` | | The second VM is removed |
| `nothing_left` | | The sweep at the end finds nothing |
| `volumes` | | The host counts no disk that no guest names. Its pull does that every five minutes (`relay_agent_host_pull_orphan_volumes`), and only a count that began after the last destroy is taken: the step waits for it, for at most ten minutes (`gate.volumes_wait_seconds`), outside the run's own time. A disk that is left (`left`), a host that could not count (`disks_not_counted`), one that did not count since (`no_count_since_the_last_destroy`) or that says nothing (`no_count_of_the_host`) fails the run. Nothing is deleted: the names are in the journal of the host's pull. A run that failed before does not wait for it |

It takes about nineteen minutes after the wait, and up to four more: the provider gives a number whose VM was just removed two
minutes of rest, before `keep` and before the second VM of `disk`. **`gate.run_seconds` (31 minutes) is the end of its work**: no step begins after it, and
a command that still runs is cut. What is there is removed, and the run failed (`out_of_time` at `nothing_left`). A run in which every step
takes as long as it may does not fit into it and ends that way: it is no pass, and it leaves nothing.

A failed `forbidden_proof` does not hide the steps after it. After any other failure the run only cleans up: what comes next
would say nothing, or would say it of a host that is not as it must be. The verdict is `passed: "true"` only when every step
of the table is there and passed.

**A run is made once.** From `gate_started` in the log on it has a verdict, also when something ended it before its last step:
`passed: "false"`, and `ended_by` with the code (`heat_stopped`, `r0_not_passed`, `terminated` for a pod that was ended).
`ended_by: not_ended` stands there while the run is on, and it stays when the pod was killed or the last write failed: it is a
verdict only once the Job has ended. The same run id does nothing as long as that verdict is stored, and another try is a new
`runs.gate`. When the log says `gate_record_not_written`, or the record was lost, another try needs a new `runs.gate` too:
nothing else keeps the same id from running again. **A merge that changes one of the three programs, the gate's image or `runs.probe`
replaces the Job of the last run**: a Job cannot be changed, so Flux deletes it and makes it again, as its annotation `force` says. The new
one finds the verdict, says `already_recorded` and ends; it asks nothing of Proxmox and writes nothing. The pod's log goes with the old Job.
The record stays, and Loki has the log for seven days. **No new `runs.gate` and no change of the three programs
while a run is on**: Flux starts a second gate beside the first, and each removes the VMs of the other.

To run R1, one pull request with `site.yaml` and, for the first run, one line of the Job. It is merged after R0 is judged and the test
VM is gone, never beside the pool's plan ([the stops](#before-a-run-of-the-gate)). The merge starts the run. The gate asks for R0's
verdict itself and waits for it for an hour. **An R0 that did not pass within that hour takes a new `runs.gate`.**

1. `runs.gate_image`: `publication.image` of the receipt that relay's worker images workflow writes for
   `vm-provider-cli`, a name with a digest and never a tag ([below](#where-the-image-comes-from)).
   The render refuses an image while the hosts' CA certificate is not recorded, because the CLI could not connect.
2. `runs.gate`: the run id. A new one runs the gate again.
3. For the first run only: remove `suspend: true` from `r1-gate-job.yaml`.

The CLI's configuration is not part of it: `scripts/relay_agent_site.py` writes it. The gate's VMs have the VMIDs from
`relay.gate_from` of `site.yaml` to the end of the agent band, which no agent gets, and the site id `relay.gate_site_id`,
which no real site has. The driver removes only VMs that have both, and stops when another VM is among them
(`unexpected_vm_in_band`).

**Its evidence** is the whole output of the CLI: each line stands in the Job's log as `{"event": "cli", "line": …}`, and the
last line of each `gate` step also in the record, as `said` (its seconds, its code and its details). A line that holds a
credential would be left out and named `cli_line_withheld`.

**A repeat after real agents exist stops at `read`.** The CLI refuses when it sees a VM outside the gate's own VMIDs. That
is right for R1, which comes before the first agent.

### Before a run of the gate

**Two stops, before every merge of a new `runs.gate`.** The operator reads both from the Proxmox API of `ai-node3` right before the
merge and puts what the two answers say on these points into the pull request. **That is no command on a host:** it is a `GET` with a
token that may audit and change nothing (`Pool.Audit` on the build pool, `VM.Audit` on its VMs). While one does not hold, or nobody has
read it, the pull request is not merged. The gate itself waits an hour for the end of the test VM; for the protection no program asks
before the run. A run that has waited in vain, or that begins without the protection, fails and is used up.

1. **The test VM is gone, on the host and not only in the commit.** `test_vm.enabled` is `false`, that plan is applied, and
   `GET /pools?poolid=<build pool>` names one member, the VMID of the template. An answer that does not name the template says nothing
   about the test VM. The gate's token sees that pool. While the test VM is there the gate waits (`other_vm_seen` in its log), for at most
   an hour in all, and then fails at `read`. For an agent's VM it does not wait: that one it refuses at `read`.
2. **The template is one, and its protection is on.** `GET /nodes/<node>/qemu/<template VMID>/config` has `template` 1 and `protection` 1.
   A build that is still on is refused at `read`. Without the protection the proof does not send the delete of the template and counts
   that row as failed, so the run cannot pass.

### Where the image comes from

No relay release lists or signs it (relay repository, `deploy/vm-provider-cli/README.md`, "Pin the image"). Somebody
dispatches relay's `.gitea/workflows/worker-images.yaml` on `main` with `source_commit`, the full id of a commit of `main`,
and `images` = `vm-provider-cli`. The run builds and pushes the image, reads it back and writes the receipt
`worker-image-vm-provider-cli-<run>.json`. The pull request here takes one value from it, once.

**What the owner compares before the merge**: the digest with the receipt of that run, and the receipt's `sourceCommit` with
`main` of relay, in a clone of it: `git merge-base --is-ancestor <commit> origin/main`. The image holds the provider's test token while it runs, and no signature stands behind it.

**Why the automation does not propose it yet.** `relay-agent-plan-review` could: it opens pull requests with its job's own
token, and one more proposal, `relay-agent/gate-image`, needs no new right here. It cannot know what to propose. The receipt
is in the relay repository, which is private, so reading it takes a credential that no job of this repository has. The
registry can be read without one, but it says only that somebody pushed the image, not that a run on `main` did.

**What closes it, without a new credential**: a relay release builds and signs this image too, as v0.30 added
`relay/vm-guest` (`SIGNED_REPOS_BY_LINE` of `scripts/relay-image-sign.py`). A signature there means that the reviewed
release's own run made the digest. Then a job here finds the image in the registry by the tag of the release that is pinned,
verifies the signature with `docs/keys/`, as `scripts/relay_agent_guest_units.py signature` does for `relay_artifact`, and
proposes `runs.gate_image`. `runs.gate` and the `suspend` line stay the owner's: they are the decision to run the gate.

What the gate does not prove:

- **The provider's contract suite does not run against the real API.** The six clauses do not ask for it, it takes one to
  two hours and many VMs at once, and ai-node3 gets no load tests.
- **The network rows give one number here, not a report.** The provider's token may write a file in a guest and read
  none (D22). So the driver puts two lines in front of the probe that make a directory named after its exit code, and finds
  out which one exists by writing into it. 0 is a pass, and `asked` in the step's record has the rows of the request with
  another number. For what each of them said, run the probe on the applier's test VM (R0), whose token reads the report.
- **`reboot` is the kernel's own restart**, asked for by a file write to `/proc/sysrq-trigger`, not the command. The host
  sees the same reset.
- **The IPv6 target proves little**: the agent network has no IPv6, so nothing leaves the VM.
- **A name at the edge is refused by the edge, not by the host.** The host's table sees an address and a port.

**Heat.** Every start waits for or asks the limits first. The CLI makes and starts the two VMs of `disk` by itself, so while
that step runs the driver asks twice a minute what a start needs, and ends the step when the host is too hot for one. A
stop for heat ends the CLI, powers off every VM of the gate, and is recorded like the others
([After a heat stop](#after-a-heat-stop)).

**When the gate's pod dies** nobody takes its VMs over. The host stops each at its deadline, at most
`gate.vm_deadline_seconds` (30 minutes) after it was made, and the next run of the gate removes them.

The gate's login for the test token (OpenBao role `af-app-relay-agent-vm-gate`, read on
`af/data/relay-agent-vm/provider-test` only, ServiceAccount `relay-agent-gate-eso` of namespace `relay-agent-gate`) is made
by `kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml`.

## The record of the run of the agent VM

Run 2 (relay repository, `docs/plans/2026-12-25-vm-provider/releases.md`) is a person who clicks in the product.
`scripts/relay_agent_trial_check.py` reads beside it, changes nothing and writes one record with one line for each row.
It runs where `scripts/relay-operator.py` runs, and needs no login of its own.

### The run, step by step

Everything that a person does or looks at, in order. **Approver** is the person who clicks in the product, **operator** the one at the
commands; it may be one person. The letters are the commands and texts below the table. The words of the product's pages are those of Relay
v0.31.5 and v0.31.6.

**There is one clock. Minute 0 is the approval (8), and every minute of this list counts from it.** What comes before it is counted in lines
of the watch. The numbers under "When" are what the plan expects. These are the limits, and **the operator keeps the clock**: writes down the
time of minute 0, and calls out each of them.

- **Minute 8**: the agent is "Ready" by then, or it is stopped (9).
- **Minute 15**: "Stop agent" is clicked and confirmed on its review by then, whatever is missing (14). So the wait for the task's answer ends
  at minute 12 (12).
- **Minute 25**: the VM is gone by then. If it is not, the operator pauses the site at once and decides, as for a reason of safety (15).

**The watch has a time of its own**: an hour from its start at the latest. The approval comes in the first ten minutes of it (8), so fifty are
left for the rest, and the longest way that this list allows is over before that. It ends by itself: five minutes after the removal (17) at the
earliest, and only when nothing but the empty fleet holds the place of the site (18). Once the agent is approved, nobody ends the watch by
hand, also when the run has failed: it only reads, and once the VM is gone, nothing of the run is left on the host.

| No. | When | Who | What exactly | Where | How long | If it does not fit |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | before | operator | The line `components: [recovery]` is on main, and its merge is the last one before the run. The Job's log (A) ends with the line `following` | Git, operator's machine | "Stop" (14) has to come within six hours of that merge | One pull request takes the line away, another one brings it back; then look again |
| 2 | before | operator | Write down the id and the name of the installation (B), the route of the local model (`model_policy` of `python3 scripts/relay_agent_runtime.py show`; that program comes to main with the wiring of the site's agent), and the line L. Put the three acts of C ready, each with an id of its own. The task is the one in the relay repository, `docs/plans/2026-12-25-vm-provider/releases.md`, "The task of run 2": put its message, its scope and its brief ready to copy, and once minute 0 is known (8), write down the time of minute 12 in the approver's local time | operator's machine | no limit | Do not begin |
| 3 | before | operator | Read the counters of the outer filter (D) and keep what it prints: they still count what the earlier runs did | host `ai-node3` | until the agent's VM is made (8) | Do not begin |
| 4 | right before the pause (5) | operator | No VM between 9100 and 9159 is on `ai-node3`, and no fleet of an earlier run is on the site: what the watch sees counts from its first line on. Look at the Job's log (A) and write down the pod that its line `following` names. Then start the watch (E) in a terminal of its own, write down the time, and leave it on. It first compares the clock of this machine with the one of Prometheus, says how far they are apart, and begins only within half a minute. It prints one line after each look, and then waits twenty seconds; a look is two calls of some seconds, so the lines are further apart than that. After its first line compare the two images that the program reads itself (F): `equal` | operator's machine | The approval (8) has to come within ten minutes of this start. The watch ends by itself (18), an hour after its start at the latest | Such a VM or such a fleet is there: do not begin. `do not begin` is the answer of F: end the watch with Ctrl-C. The watch itself ends with `do not begin`: it has left no file. When the clocks are too far apart, set the one of this machine through its own time service. When Prometheus did not say its time, look why. Then the same command again |
| 5 | after 4 | operator | When the watch has said "The site was seen offered", pause the site (C, the first act), right after a line of the watch | operator's machine, the second terminal | the twenty seconds after that line: then the watch asks the hub again | Exit 7 with `refusing`: nothing was sent. The same command again right after the next line. The watch has not said it after five lines, for example because they name the `fleet-limit` of an old fleet: do not begin, and end the watch with Ctrl-C |
| 6 | after the first line with `cluster-not-ready` | approver | "New conversation", type the line L and click "Send", **not Enter**. The review says "Approval blocked" and "This VM site is paused. Ask the installation operator to end the pause, then refresh this review.", "Installation" begins with "Unavailable", and the button "Approve fleet and agent" cannot be clicked (`refused-cluster-not-ready`; that word is the watch's, the page does not have it). Then "Cancel": while a review is open the Assistant takes no other request | the product, Assistant | until the operator ends the pause (7), which waits for the "Cancel" | "Installation" names a site, or the button can be clicked: do not click it, the run has failed. "Cancel", then 7, and no 8: tell the operator, who ends the pause. Another reason below "Approval blocked" is not this refusal: the same, "Cancel", then 7, and no 8. A list of fleets and no review: Enter was pressed, so the line again with "Send" |
| 7 | after the second line with `cluster-not-ready`, and after 6 | operator | Look at the Job's log (A) again: it still ends with `following`, and names the pod of 4. Say so to the approver, and end the pause (C, the second act), right after a line of the watch | operator's machine | twenty seconds, as in 5 | Exit 7: as in 5, with the same id. No `following`: tell the approver that there is no 8, end the pause all the same, and begin again with 1 on another day. Another pod than in 4: there is no 8 either, as a third pod in the watch fails the run. End the pause, end the watch with Ctrl-C, and begin again with 3, with other files and new ids. 6 did not fit: end the pause all the same, and there is no 8 |
| 8 | after the operator's word that the Job follows (7), and the first line after the pause that says `agent: none` and `offered` | approver | A line that says `fleets not read` is not enough: one answer has to show that the pause left no fleet (`no-fleet-made`), and after the approval none can. Then the line L again, with "Send", and **no task in it**. The review has under "Fleet" the name of the watch and "limit of 1 agent", under "Installation" the site, and under "Approved token limit" a sentence that begins with "No token limit". Write down the last two for the file G. **Of "Installation" only the name before the first ` · `**: what is free and the time stand behind it, and they are not the name. Then "Approve fleet and agent": **this is minute 0**. Write down who approved and when, in UTC (`approval-names-site-no-limit`), and tell the operator that time | the product, Assistant | within ten minutes of the start of the watch (4). A review stands for fifteen minutes | The ten minutes are over, or the watch has ended: do not approve any more. "Cancel", end the watch with Ctrl-C, and begin again with 3, with other files and new ids. Another installation or a limit: do not approve, the run has failed. The button says "Approve fleet": the agent is missing, so "Cancel" and the line again. Still "Approval blocked": "Check again" after the next such line. A review that is over: make it again |
| 9 | 0 to 4 | operator | Write down the number of the new VM: it is between 9100 and 9159, and the only one there | Proxmox, `ai-node3` | By minute 8 the agent is "Ready". **These eight minutes are a deadline of their own**: the record has its own limit, the same eight when the watch got no other one (`--ready-seconds`), and that one moves nothing here. **For these eight minutes nobody stops, deletes or removes anything, unless the page says "Ready" or "Failed"**. That holds for an ordinary stop. A reason of safety does not wait for it (below the table). In this time, and after a stop or a pause until the VM is gone, nobody restarts or replaces the pod of the site's agent: it alone remembers the start | At minute 8 neither "Ready" nor "Failed", with a VM or without one: the operator says stop, and the approver clicks "Stop agent" (the clicks of 14, and nothing else of it). The VM is gone within about five minutes; an earlier click ends nothing sooner. A VM is still there at minute 15: read the host, change nothing, and ask the authors of this list. The agent says "Failed": **no "Retry start", a second start never passes**: run 2 shows one clean start. The watch runs on through the clean-up and ends by itself: nobody ends it by hand. The approver clicks "Manage <fleet>" and "Delete fleet" **in the Assistant, on the card of 8**, and approves it. The page Fleet refuses it while an agent is in the fleet. It has to go: the site allows one fleet, and an empty one counts. When the fleet is gone, read the host, and look at the Job's log (A). It still ends with `following`: once the watch has ended, begin again with 3, with two new words for the fleet and the agent, other files and new ids. Otherwise begin again with 1 on another day. Each start counts against the limits of the site's policy, also one that failed |
| 10 | as soon as that VM is there, **before the first task** | operator | Read the whole `imageDigest` of that VM (H) and give it to I. Only when I says `equal: the agent may get its first task`, say yes to the approver (`vm-has-the-approved-image`). Read the line `relay-image-digest=` of the template too (H) and write it down beside the record, as a note of yours: Relay's own refusal `image-mismatch` rests on that line, and the program does not compare it | host `ai-node3`, then operator's machine | Until the yes the agent waits, and minute 15 stays (14) | `THEY DIFFER`: **run 2 is void. No task, and the operator pauses the site at once (C, the third act), whatever the page says**: a VM with an image that nobody approved is a reason of safety (below the table). `one was not read`: the same command again, and no yes before it says `equal`. An error about the file of `--out`: the look was not kept, so there is no yes. The same command again with another name, which goes into J as well. The line of the template is another one than the three: the same as `THEY DIFFER`, and tell it with the record |
| 11 | 4 to 7, while the VM runs | operator | Read the counters again (D) and compare with 3: the rule that accepts the edge on port 443 has counted more, the rule `drop_registry` has not | host `ai-node3` | until "Stop" (14) | Keep both readings. More at `drop_registry` is a finding (`relay-agent-outer-filter.md`, "Reading the logs"); the run goes on |
| 12 | 4 to 7 | approver | **After the operator's yes (10), not before**: on the agent's card, which says "Ready", click "Give task". Put the brief of 2 under "Task brief", and the message under "Task message": without a message the button stays grey. The page has filled in "Task scope" and "Deadline (local time)": replace them by the scope of 2 and by the time of minute 12. Then click "Show messages and send" ("Send", when the messages are shown already). Its `docker compose up` and its test end well (`compose-ran-its-test`), and the answer holds the change as text (`answer-holds-the-change`) | the product, Assistant: the card of 8 shows the agent, and "Give task" opens its conversation there | three minutes in the plan, and until minute 12 at the latest: the stop has to be confirmed by minute 15 (14). The messages are shown for ten minutes, and "Show messages" opens them again | No "Give task": a review is open, or the agent is not "Ready" yet, and then 9 says until when. No answer by minute 12, or the "Ready" came too late for the task: the operator says stop, and the approver clicks "Stop agent" (the clicks of 14, and nothing else of it). What was not seen stays `not read`. The test or the answer is wrong: the same. The agent asks for a login, or reaches something that it must not: the operator pauses the site at once (below the table) |
| 13 | 7, after the answer (12) and before "Stop agent" | operator | Read the requests of this agent's key, chosen as Source. At least one is a request that the local model answered: the page says "Answered" (`local-model-answered`). Every one of them went to the local model (`only-the-local-model`). Write both down | the Router's console, Activity | until "Stop agent" (14): that revokes the key, and the page then offers it no more | Another model: the run has failed, and the operator pauses the site at once (below the table). None says "Answered": read it again right before 14. Without the look the checks stay `not read` |
| 14 | 7, after 11 and 13 | approver | The operator sees that the Job's log (A) still ends with `following`, and that the watch has at least four lines that say `ready` or `running`: from the first to the fourth is more than a minute, and Proxmox's VMs are read once a minute. At least two of them came after the `equal` of 10: the look of the second one began after it. Then "Back to Assistant", on the agent's card "Manage <agent>" and "Stop agent" (**not "Remove agent"**, which stands there too), and on the review "Stop agent" once more. Write down the time. Nobody deletes a pod by hand | the product, Assistant | as soon as 11 and 13 are done and these lines are there. **The last click, on the review, comes by minute 15 at the latest, whatever is missing by then**. After the click the agent can be `stopping` until its last lease is over. When it still is seven minutes after the click, the operator looks as 15 says. The VM has to be gone by minute 25 all the same. A review stands for fifteen minutes | These lines are not there in time for that: stop all the same. `vm-has-the-approved-image` and `one-delete-sent` can stay `not read` then, and the run has not passed. No `following`: the run cannot pass, and **the agent is stopped all the same, with "Stop agent" as here**: the stop needs no Job. Wait until the watch says `stopped`. Then the operator looks at the host: the VM of 9 is gone, Proxmox's list (K) has one delete of it with `OK`, and its disk is on its holder (16). Then the approver removes the agent (17), and only after that deletes the fleet (22). Begin again with 1 on another day |
| 15 | 7 to 10 | both | Wait until the watch says `stopped`. Until then it says `stopping`, also when the VM is long gone: the hub waits until the agent's last lease is over, and that is up to five minutes | operator's machine | until the agent's last lease is over. Seven minutes after the click (14) the operator begins to look | `failed` or `held`: stop the run. `unknown` with `offer-expired` every thirty seconds in the log of the site's agent is no fault: the VM still shuts down. Still `stopping` seven minutes after the click: the operator reads the Job's log and the log of the site's agent (A), and the log of the delete on `ai-node3` (K). The VM is gone and it still says `stopping`: wait, nothing of the run is left on the host. **The VM is still there at minute 25**: no "Remove". The operator pauses the site at once (C, the third act) and decides, as for a reason of safety (below the table), and the run has not passed. The pause leaves a stop that is under way alone. See whether the pod of the site's agent runs (A): it alone deletes the VM |
| 16 | 10, before "Remove" | operator | The agent's VM is gone, and its disk is on its holder: of the VMs 9160 to 9179 the one whose description has the agent's id as `assetId` and the number of 9 as `at` has the disk as `scsi1` (`disk-on-its-holder`). The watch prints the id. Then tell the approver that 17 may begin | Proxmox, `ai-node3` | until "Remove" (17). The disk stays there after it too, so a look that was forgotten can still be made before another agent starts | No such holder, or no disk: no "Remove", and read the host |
| 17 | 10 to 12, after the operator's word from 16 | approver | On the agent's card, which says "Stopped": "Manage <agent>" and "Remove agent", and on the review "Remove agent" once more | the product, Assistant. On the page Fleet the same is "Delete agent" and then "Review in Assistant" | at once after 16: the watch needs at least five minutes after it, and ends an hour after its start at the latest | No "Manage <agent>": the card still says "Stopping", so "Refresh". Otherwise read the host; the agent no longer runs |
| 18 | after 17 | both | Nothing: no other agent, no other fleet and no pause, until the watch ends by itself. It looks on until only the empty fleet holds the place of the site, and for five minutes at least. Nobody ends it by hand. Until 22 it says `not offered: fleet-limit`, and that is no fault | operator's machine | until an hour after the start of the watch at the latest | It ended by then and something else held the place: `slot-free` has not passed, and the operator finds the reason before the next fleet. It ended before: what it did not see is `not read` |
| 19 | after the run | operator | In the list, find "Queued an environment lifecycle action" beside the name of the approver, from the time of 14, and open it. Its detail shows its number as "event <number>", and the hub's address with `/api/activity/<number>` shows its `details`: the action `destroy` and an `operationId`, which goes to J (`recovery-of-this-delete`) | the product, Activity, in the same browser | no limit | Another action than `destroy`: it is not this event. Two with `destroy`: neither is taken, and the check stays `not read` |
| 20 | after the run, the same day | operator | Save Proxmox's list of the deletes (K), for "exactly one delete was sent" (`one-delete-sent`). Its whole output goes into `run2-deletes.json` on the machine where the record is made (J) | host `ai-node3`, then operator's machine | the same day: the list holds the newest fifty | No delete of an agents' VM (9100 to 9159) from the time of the watch is in it: it was saved too late, or from another host. No log or metric has it, so the check stays `not read`. Two of them: the check is `failed`. One of another VM than the one of 9: `failed` too when Proxmox's exporter showed the VM of 9, and otherwise `not read` |
| 21 | after the run | operator | Write the record (J), and give `--seen` only for what somebody really saw: the names stand in a table of their own below. Below each check that a person can answer, and that is `not read`, the record says what to read, and where | operator's machine | within seven days: Loki keeps the logs so long | It may be asked again, with another `--out`. A record is never written over |
| 22 | after the record is accepted | approver | Delete the empty fleet: "Manage <fleet>" and "Delete fleet", and approve it. It holds the one place of the site, and the next fleet needs it | the product, Assistant | before the trial's first project | The fleet still has an agent: 17 comes first |
| 23 | after the run | operator | Take the line of 1 away | Git | with the next pull request | Nothing waits for it |

**For a reason of safety the operator pauses the site at once (C, the third act), also in the first eight minutes, and whatever the page
says.** What is such a reason stands in the relay repository, `docs/plans/2026-12-25-vm-provider/trial.md`, "It stops the trial". **The pause
is the order, and not the end.** The command ends with 0 when the hub has taken it. With another end it says what to do, and the same id is used
again. From then on Relay makes no new machine. The guest of a start that is under way gets no key, but its VM can run on without one until
about six minutes after the approval, and the page goes on saying "Starting", also when it is gone. An agent that is "Ready" loses its key for
Relay at once. The one for the model is withdrawn at the Router, which can take longer, and the site's agent removes its VM. All of that is
done when `call list-fleets` says `stopped` or `failed` for the agent, and not before. Until then it says `held`, for up to five minutes after
the VM is gone, and after a pause that is no fault. When its removal, or "Delete fleet", was approved before the pause, it says neither of the
two: then all of that is done when the VM is gone from the host and the agent is no longer in `call list-fleets`. So the operator looks at the
host, and changes nothing there. The VM of a start is still there at minute 15, or another one five minutes after the pause: ask the authors of
this list. **While the pod of the site's agent does not run (A), nothing stops or deletes a paused VM**: the operator looks at that pod first.
If it cannot be brought back at once, a last resort on the host is the operator's own decision.

**Stop the run** means: the approver clicks "Stop agent" and approves it (as in 14), or the operator pauses the site (C, the third act), and
the site's agent then removes an agent that runs. For an ordinary reason neither is done before the page says "Ready" or minute 8 has come
(9). It is the same where this list says stop in 9 and 12: only the clicks of 14 count there. What 14 waits for, the looks of 11 and 13,
`following` and the lines of the watch, belongs to a good run, and nobody waits for it here. Then read the host. A machine that nobody can
account for is left standing for the operator. Both ways ask the site's agent for the same delete, and neither needs the Job of 1. An agent
that says "Failed" has no "Stop agent": for it there is 9. After the third act the site stays paused. To end that is an act of its own, with a
new id: the one of 7 was carried out, and it ends no later pause.

**After a stopped run** the approver removes the agent (17) and deletes the fleet (22), after the operator's word on the host (16): an empty
fleet holds the one place of the site. The Job of 1 acts once, so before the next run both pull requests of 1 are needed again: one takes the
line away, another one brings it back.

**The watch ended during the run**: this run cannot pass. A second watch needs another file, and the record takes one. The agent is stopped
and removed all the same (14 to 17); its card says what the watch would have said.

```sh
# A  the Job that deletes the pod of the site's agent
kubectl --context admin@ai -n relay-vm-agent logs job/relay-vm-agent-recovery
# the pod of the site's agent itself and its log, when a stop does not end (14, 15), and after a pause for a reason of safety
kubectl --context admin@ai -n relay-vm-agent get pods
kubectl --context admin@ai -n relay-vm-agent logs deployment/relay-vm-agent -c agent
# B
python scripts/relay-operator.py call list-installations
# C  in the second terminal, where these ids are set: E keeps its own busy. An id for each act, made before; the same one again when the
#    same act is repeated. The third act is for a reason of safety, for "Stop the run" and for a stop that does not end (15)
pause=$(python3 -c 'import uuid; print(uuid.uuid4())'); resume=$(python3 -c 'import uuid; print(uuid.uuid4())')
stop=$(python3 -c 'import uuid; print(uuid.uuid4())')
python scripts/relay-operator.py call pause-vm-site <installation id> --expect-name <its name> --operation-id "$pause"
python scripts/relay-operator.py call resume-vm-site <installation id> --expect-name <its name> --operation-id "$resume"
python scripts/relay-operator.py call pause-vm-site <installation id> --expect-name <its name> --operation-id "$stop"
# D  on ai-node3
nft list chain inet relay_agent_outer forward_from_agent
# E  in a terminal of its own; everything else goes into a second one
python scripts/relay_agent_trial_check.py watch --site <installation id> --fleet <name of the new fleet> --out run2.jsonl
# F
python scripts/relay_agent_trial_check.py image --in run2.jsonl
# H  on ai-node3; the same value stands in the VM's Notes, in the first line
pvesh get /nodes/ai-node3/qemu/<number>/config --output-format json | grep -oE 'imageDigest[^0-9a-f]+[0-9a-f]{64}'
# the line of the template, which Relay compares itself
pvesh get /nodes/ai-node3/qemu/9300/config --output-format json | grep -oE 'relay-image-digest=[0-9a-f]{64}'
# I
python scripts/relay_agent_trial_check.py image --in run2.jsonl --vm <number> --vm-image <64 hex digits> --out run2-image.json
# J  and `--seen <name>` for each thing of the table below that somebody really saw
python scripts/relay_agent_trial_check.py record --in run2.jsonl --out run2.json --route <route of the local model> \
  --image run2-image.json --approval run2-approval.json --tasks run2-deletes.json --stop-operation <operationId>
# K  on ai-node3; its whole output goes into run2-deletes.json on the machine where the record is made (J)
pvesh get /nodes/ai-node3/tasks --typefilter qmdestroy --output-format json
# on ai-node3, the log of one delete, only when a stop does not end (15); the first one also lists a delete that still runs, with its <upid>
pvesh get /nodes/ai-node3/tasks --typefilter qmdestroy --source all
pvenode task log <upid>
```

| Name for `--seen` | What somebody saw | Step |
| --- | --- | --- |
| `refused-cluster-not-ready` | The review of the paused site says "Approval blocked", and its button cannot be clicked | 6 |
| `compose-ran-its-test` | `docker compose up` and the test of the task ended well | 12 |
| `answer-holds-the-change` | The agent's answer holds the change as text | 12 |
| `only-the-local-model` | Every request of the agent's key went to the local model | 13 |
| `disk-on-its-holder` | The VM is gone, and its disk is on its holder | 16 |
| `no-vm-made` | No VM was made between the pause and the approval | only after a `not read` |
| `ready-in-time` | The agent was ready within the limit after the approval: eight minutes, or what the watch got (`--ready-seconds`) | only after a `not read` |
| `local-model-answered` | The agent's key has a request that the local model answered | 13, and only after a `not read` |
| `agent-pod-replaced-once` | One pod of the site's agent was replaced in the stop, and only one | only after a `not read` |
| `agent-gone` | After "Remove" the agent is not in the fleet any more | only after a `not read` |
| `no-vm-left` | After "Remove" no VM of the agents is there | only after a `not read` |
| `agents-log-has-no-alarm` | The log of the site's agent has no alarm | only after a `not read` |

The first five no source has. The last seven the record reads itself. One that is `not read` has a sentence in the record: a person reads what
that names, and writes the record again with the name. Such an answer is recorded as the person's. **It changes no `failed`**, and the record
keeps it all the same.

L is the one line that the approver types in the Assistant, in 6 and again in 8:

```text
/fleet create quartz with an agent iris
```

`quartz` stands for the name that the watch was given (E), spelled the same, and `iris` is the agent's name. Take one word of letters and
digits for each. Relay answers this line itself and asks no model. **Enter does not send it**: a text that begins with `/` opens a list of
commands, and Enter takes the first one of them, `/fleets`. When no review comes, the sentence `Create a fleet quartz with agent iris.` asks
for the same one; that one the Assistant's model reads, and Enter sends it. The form on the page Fleet is no other way: it makes an empty
fleet only, and while the site is paused it offers no place for one.

G is the file `run2-approval.json`. `installation` is the name before the first ` · ` and nothing behind it, and `tokenLimit` the sentence
as it stands on the page:

```json
{"approvedBy": "<name>", "approvedAt": "<2027-01-31T14:05:00Z>", "installation": "<name of the site>", "tokenLimit": "<sentence>"}
```

**The record has the name of the person who approved in it: it and this file go into no repository, no request, no message, no log and no
public place.**

`--ready-seconds` of the watch is another limit of `ready-in-time` than eight minutes after the approval, when the plan got one. It stands
before the run begins, and the record names it (`readySeconds`). It does not move the eight minutes of 9: after those nobody waits any longer
for an agent of which nothing is heard.

Each look of the watch is two calls of `relay-operator.py`, and each of them gives the automation identity admin and takes it back. When that
cannot be confirmed the watch ends at once and says so. It does the same when a call did not take the admin back because its
Lease was not surely its own any more: then run `relay-operator.py revoke`, but only once the Lease is free (`relay.md`). Only
one such call runs at a time, so another call of the operator during a look is refused (5). A look of the watch that is refused in the same
way is not read, and the watch goes on.

### What the record says

`record` reads the log of the site's agent and of the Job that deletes its pod (`relay-agent-runtime.md`, "Run 2"), Proxmox's list of VMs
and the Router's counter for the time of the watch, from Loki and Prometheus, and judges.

- **A check is `passed`, `failed` or `not read`, and only a run in which everything passed has passed.** Each check is judged in this order.
  Something that speaks against it, at any time of the watch and in any source, makes it `failed`. Where too little was read to say that
  something is absent, or a thing is not confirmed, it is `not read`. Otherwise it is `passed`. So an observation that is missing can make a
  `passed` a `not read`, and never a `failed`; and it takes nothing away from what does speak against a check. The program has a table with
  what speaks against each check, and with what has to be there for `passed` (above `class Run`).
- What the sources do not say is not guessed from them. Where a person can read it instead, the record says in one sentence what and where
  (`byHand`). Where nobody's answer fills a check, it says why (`notFilled`). A check without either is the hub's own word, and the watch missed
  it. A source that did not answer stands in `unread`: then write the record again (J). Loki gives at most 5000 lines, the oldest first: of a
  longer log `unread` says `only its oldest lines`. What these have counts, and nothing is absent because they do not have it. The record keeps
  the times of the log as Loki has them, in nanoseconds. What a person said is named as that. It fills what is `not read`, and it changes no
  `failed`. `answers` has every `--seen` that was given, and which of them filled a `not read`.
- The watch keeps when each of its calls began and when it ended, because an answer is of some moment between the two. What a look shows
  counts from the end of its call on, and up to the start of it. Prometheus is asked for what it read, each value with the time at which it
  read it: every minute Proxmox's list of VMs (`no-vm-made`, `no-vm-left`), every thirty seconds the Router. Without such a value from the
  time that a check is about, the check is `not read`. A VM of the agents that is there makes `no-vm-made` `failed` from the first line of the
  watch up to a minute before the last look before the agent, and `no-vm-left` from two and a half minutes after the removal to the end of the
  watch.
- **The clocks of Prometheus and Loki can be a minute away from the one of the operator's machine**, which gives the looks their times. When the
  watch begins it compares that one with the clock of Prometheus, and with more than half a minute between them it does not begin. Its file and
  the record keep the difference in seconds (`clockAhead`, with a minus when the machine was behind). The other half is for what changes during
  the watch, and for the clocks that nobody compares: the one of the host, and those of the nodes that give Loki's lines their times. What lies
  within that minute says nothing, for or against: a VM in the last minute before the agent leaves `no-vm-made` `not read`, a report with the VM
  or without a disk in the first minute after `stopped` leaves `disk-on-its-holder` `not read`, and a rise of the Router's counter in the first
  or the last minute of the running agent is none.
- The run is one agent: the first one of the fleet, by its id, in its first life. Another one on the same installation, a second VM of the
  agents, or the same one started anew, fails the run. The fleet may get another name.
- `vm-has-the-approved-image` compares three whole values: what the operator read on the host, the record of the build (ConfigMap
  `relay-agent-vm-image`) and the approved input of the site on main. `image` does that before the first task and keeps the values and the
  time; `record` adds that it was the one VM of this run, and that a look which began after it still has the agent running (14). **Nothing in
  the product holds the task back, and no source says when it was sent**: that it came after the operator's yes is the word of the two persons.
- `ready-in-time` is `passed` when the time from the start of the last look without the agent to the end of the first one that says ready is
  within the limit (`readySeconds`). It is `failed` when a look that began after the limit still has the agent waiting, counted from the first
  look with it, and when the agent failed before it was ready. It is `not read` when the limit lies between the two, and when no look says
  ready: it can have been ready in one that was not read. Then the hub's Activity has both times to the second.
- `local-model-answered` is a rise of the Router's counter from one value to the next, both read at least a minute after the agent was ready and
  at least a minute before the last look at the running agent. A rise before or after that, and a counter that fell, say nothing: the check is
  `not read`. The counter has no key, so whose requests they were is step 13.
- `recovery-of-this-delete` compares two ids: the operation that the Job acted on, and the one that the hub queued at the click (19). A line
  of the Job with another operation makes it `failed`.
- `agent-pod-replaced-once` needs the Job's word that it deleted the pod, and one other pod whose first line is not older than the Job's line on
  that. Pods are counted over the whole watch, and not the starts of their containers. A third pod, another one that was there more than a
  minute before the Job's line, and a line of the deleted pod from two and a half minutes after the Job's line or later are `failed`. The rest is
  `not read`. **So is a log without another pod**, also when the Job confirms the deletion: the collection of the log can have stopped before
  that pod came, and Loki's answer does not say so. Then look at the pod itself, at its name and its age (A).
- `disk-on-its-holder` is step 16. The reports of the site's agent count the disks of the whole site: one that has a VM or no disk makes the
  check `failed`, whatever the person saw, from a minute after the first look that says `stopped` to the end of the watch, or from a minute after
  the removal on when no look says it. In the minute before that it leaves the check `not read`, and no `--seen` fills it. Relay deletes no disk,
  also not when the agent is removed.
- `one-delete-sent` is the one delete of an agents' VM in Proxmox's list from the time of the watch. It is of the VM that ran, and in the time
  of the stop. The host's clock and the one of the operator's machine may be a minute apart. A list without any such delete is `not read`, and
  so is one that does not say how it ended. Two of them, one of a VM that Proxmox's exporter did not show beside the one that it did, or one
  that did not end with `OK` is `failed`.
- `agent-gone`: the last look decides. When it still has the agent, the watch ended before the removal was seen, and the check is `not read`.
  It is `failed` when the agent was missing in an earlier look and the last one has it again.
- `slot-free` holds against the slot whatever the hub names, except the limit of fleets, the general channel and the spent uses of the
  policy: the fleet stays when its agent is removed. The last look decides. Such a name makes the check `failed` when that call began two and
  a half minutes after the removal or later: before that the hub can still wait for the stop. The slot has to be seen taken before
  (`slots-in-use`). **And the watch has to reach its end**: one look that began five minutes after the removal or later, read the fleets, and found
  nothing that holds the place. The removal is the first look without the agent after the last one that has it. A watch that was cut off before
  has no such look. Then the check is `not read`, the record names the seconds that are missing, and no `--seen` fills them: the run has not
  passed.
- `agents-log-has-no-alarm`: the pod that the Job deleted ends with `admission_halted` and the code `stopped`. That one line is right when the
  Job says that it deleted that pod, and when it is not older than the Job's line on it. Every other line that needs a person is an alarm. So
  is a second end of this kind in the whole watch, whatever the Job says, and the end of a pod that starts again after it. One such end alone
  is `not read` when the Job does not say that it deleted a pod, when its log was not read, and when the end is older than the Job's line.
  **A log that stopped early has no alarm either.** So it has to show that it went on: with a report of the site's agent
  (`inventory_reported`) that has no VM any more, after its line `destroy_sent`, and in the last seven and a half minutes of the watch. The
  agent writes one every five minutes. Without such a report the check is `not read`, and the pod that runs now has the rest in its log (A).
- `onlyInCi` lists what no live run shows.

## The change notice

CronJob `relay-agent-change-notice`, every five minutes, result ConfigMap `relay-agent-change-notice`.

It reads the three Terraform objects, finds plans that wait for approval, and announces a new pending plan of
the SDN object. An object that is not there has no plan yet: the VM objects are made only after the SDN is applied, and
at a teardown they go first. Every other error of the reading fails the run. **The notice is the Prometheus alert `HostNetworkChange`** (severity `info`, tier `api`), which
Alertmanager sends to its receiver `ntfy`. The Job sends nothing anywhere: it knows no address, its network
policy opens none, and it mounts no Secret. It can only `get` the Terraform objects and their readable plans.
Its report also says what the VM image is, in one read of the ConfigMap `relay-agent-vm-image`, and which release the host with the
build seed has applied, as Prometheus knows it; what it cannot read it reports as unknown. A run that cannot read that ConfigMap
writes the report and fails. So does one that finds a state, a name, a digest or a commit in it that the image build does not write, or an
image without a state.

| Run | What it does |
| --- | --- |
| The first that sees the plan | Gives the change an id (`sdn-plan-main-0123456789-20261226T0100Z`) and writes it as the label `relay-agent-jobs/change-before` of its ConfigMap. kube-state-metrics exports the label, and `kubernetes/apps/infrastructure/monitoring/host-network-change-rules.yaml` makes the alert of it, phase `before` |
| A later one | Asks Prometheus whether that alert fires. Then, and not before, it records `earliest_apply`: ten minutes and two more for the delivery (a setting below ten is refused) |
| The same, while the alert does not fire | Records nothing and writes the label again. Ten minutes after it was raised the run fails with `notice_unheard`; the plan stays closed to approval |
| The first that finds the plan gone | Moves the id to the label `relay-agent-jobs/change-after`, for 30 minutes: the same alert, phase `after`. The plan was applied, replaced or withdrawn; what each host made of an apply is its SDN guard's to say |

What the Job cannot see is whether ntfy delivered the message: that is `AlertmanagerFailedToSendAlerts`.

**It refuses to announce a plan the hosts are not ready for.** A notice is raised only when the guard reading
succeeded, exactly `guard_hosts_expected` hosts report (the number of Proxmox hosts in the inventory; the
manifest test compares the two) and every one of them says ready. Otherwise nothing is raised, no
`earliest_apply` is recorded, the refusal and its reason (`guard_reading_failed`, `guard_hosts_not_reporting`,
`guard_not_ready`) are stored under `refusals`, and the run fails with `notice_refused`. A plan that was never
announced has no record to approve against.

A notice is keyed by the object, the plan id **and** twelve hex of the object's spec without `approvePlan`.
The source of the workspaces is pinned, so every plan of one pin has the same id; the spec is what tells two
plans apart, and a changed spec is a new notice and a new ten minutes.

`approvals_to_clear` lists every object that still carries an `approvePlan` while no plan waits: the approval
was applied and has to be emptied by a commit, which the automation opens as a pull request.

Nothing token-shaped is ever stored: every ConfigMap write of the driver (the notice, the probe report, the
gate record, the image result) is refused if a value in it equals a mounted token, or has the
shape of a Proxmox API token or an OpenBao token (`stored_value_looks_like_a_secret`; the key is named, the
value is not echoed).

### The approval report

Every run that could read the Terraform objects, also one that refuses the notice or fails because nobody heard it,
writes the ConfigMap `relay-agent-approval-report` of the namespace `relay-agent-release`. A run that could not read them
writes none, and a report older than half an hour closes the open approvals. It holds each waiting plan with its id, the hash of the committed spec its object
carries (`relay-agent-iac/spec-sha256`), whether the object changed after the plan was made, its whole
readable text, and for a network change `earliest_apply` and the refusal. Its member `built_image` is the name, the
digest and the relay commit of the VM image that the image build published, or null. `image` is the state of the build, the host
release it is of, and the release that the host with the build seed has applied. The text is the controller's
ConfigMap `tfplan-default-<name>`; it is taken only when that object names the same plan. A text that is
missing, longer than 200 KiB, or looks as if it holds a credential is withheld whole, with the reason in
`text_missing`.

`.gitea/workflows/relay-agent-plan-review.yaml` reads the report and offers each plan for approval, or
says why not. Nobody checks the notice record before an approval: an SDN plan whose notice was never seen firing,
whose ten minutes are not over, or whose guards are not ready now is not offered
(`docs/runbooks/relay-agent-automation.md`, "Approving a plan").

## Tests

All offline. The job test and the wrapper test need Linux (a memory-backed `/dev/shm`, `openssl`).

```sh
python3 -m unittest scripts.tests.test_relay_agent_vm_job scripts.tests.test_relay_agent_jobs_manifests \
  scripts.tests.test_relay_agent_host_heat scripts.tests.test_relay_agent_trial_check
bash scripts/tests/test-relay-agent-vm-build-guest.sh
bash -n scripts/relay-agent-vm-build-guest.sh
kustomize build kubernetes/apps/relay-agent-jobs >/dev/null
```

The job test runs the driver against a fake Proxmox API on the loopback address with a throwaway CA. Its stubs
for `kubectl`, the operator CLI and the 403 proof must be first on `PATH`; the test aborts when they are not.

## Remove

Delete `kubernetes/apps/clusters/ai/relay-agent-jobs.yaml` and the directory in one commit. Flux prunes every
object of the tree but one: `relay-agent-vm-heat-stops` stays, so that no commit clears a heat stop by the way. The
result ConfigMaps go with the tree; the template and the VMs belong to the Terraform objects and are not touched. Do it
while no VM of this work runs: nothing watches one afterwards.
