# Runbook: the KVM label on one CI runner

Status: **DRAFT, nothing applied.** No command on this page has been run against a runner, the
forge or any host. The helper script and the files' invariants are tested offline (see
[Checks](#checks)); what Docker and act_runner really do on a runner is not, and
[What is not proved](#what-is-not-proved) lists every such point.

This is stage S18c of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A4 "Build and signing" and "Provenance", and
section D). The agent VM image is built in a KVM guest by a Gitea Actions job (S18a). That job
needs a runner whose `/dev/kvm` is known to be there, and a way for the job to open it.

Every step here is an operator act, and the apply waits for the owner's answer to **OA1** (where
Ansible applies run from). Nothing is run by an agent session.

**The one thing to read before approving this:** the stage also asks for "the restriction that
keeps pull-request code off that runner". A label on a pool runner does not give one.
[The owner's decision](#the-owners-decision) has the two answers; the role refuses to turn KVM on
until one is written down, and the decision is due before S18a merges.

## What was found in the repository

Two facts differ from the operator's note of 2026-12-25 (item 6: "`ubuntu` is not in the kvm
group, and act_runner jobs run in containers"):

- The pool's labels are **host-mode** (`gitea_runner_label_schema: host`). A job's steps run on
  the runner VM itself, as the user **`runner`**, not `ubuntu`, and not in a container that
  act_runner starts. Containers on a runner are the ones a job starts with `docker` by itself.
- `runner` is in the **`docker`** group (`ansible/roles/gitea_runner/tasks/main.yml`, "Ensure
  runner user"). That is root on the VM. So a job on any label can already run
  `docker run --device /dev/kvm …` on any runner that has the device, and the runners are
  `cpu: host` on hosts with nested virtualisation (`kubernetes/infra/runners/main.tf`).

Neither was measured on a runner by this draft. Step 0 below reads both.

## What the change does

In the `gitea_runner` role, off everywhere by default:

| Setting (per host, in `host_vars`)                 | Effect                                                    |
| -------------------------------------------------- | --------------------------------------------------------- |
| `gitea_runner_kvm_enabled: true`                   | the checks below run; the helper is installed             |
| `gitea_runner_kvm_label: <name>`                   | names the label; no default, the operator chooses it      |
| `gitea_runner_kvm_isolation: dedicated` or `shared-unsigned` | the owner's decision; **no default**, the play fails without it |
| with `dedicated`: `gitea_runner_label: <name>` and `gitea_runner_extra_labels: []` | the runner declares the KVM label and no other, so not the pool label |
| with `shared-unsigned`: the name in `gitea_runner_extra_labels` | declares the label (host-mode, beside the runner's others) |

With the switch on, the play **fails before `config.yaml` is written** unless all of these hold
on that runner:

- `/dev/kvm` is a character device with mode `0660` and group `kvm`;
- `runner` is **not** in group `kvm`;
- the labels are host-mode and `gitea_runner_capacity` is 1, so no other job runs on the VM
  beside a build that uses KVM;
- `gitea_runner_kvm_isolation` is set, and the host's labels are the ones that answer allows.

The role refuses a host that lists the label without the switch, so the label is never live
with the device unchecked.

It installs `/usr/local/bin/gitea-runner-kvm-run`. That script starts one job container with
`--device /dev/kvm --group-add <gid of the device>`, so the process in it can open the device
whatever user the image runs as. `gitea-runner-kvm-run --probe IMAGE` opens the device read-write
as uid 65534 with no network and prints `kvm-ok`.

Its options are an **allow list**; anything else exits 4, an option Docker adds later included:

| Allowed | Limit |
| --- | --- |
| `-e`, `--env`, `--env-file`, `-w`, `--workdir`, `--name`, `-u`, `--user`, `--cpus`, `-m`, `--memory` | a value is required |
| `--network` | `none` or `bridge` only |
| `-v`, `--volume SRC:DST[:ro\|:rw]` | `SRC` is under `$GITHUB_WORKSPACE` or `$RUNNER_TEMP` after symbolic links are resolved. Never `/`, `/dev`, the Docker socket, a named volume or another job's directory |

So it refuses `--privileged`, `--cap-add`, a second `--device`, `--device-cgroup-rule`, `--pid`,
`--ipc`, `--uts`, `--userns`, `--cgroupns`, `--security-opt`, `--mount`, `--volumes-from`,
`--runtime` and `--network host`. Options are read up to the image and no further: what follows
the image is the build's command and may contain any string.

It does **not** add `runner` to group `kvm`, and it does not use act_runner's docker label
schema. Two reasons for the second: the role's reclaim, cleanup, reaper and trim all read "a job
is running" as "the daemon has child processes", which a docker-schema job does not have, so they
would treat a running build as an idle runner; and `container.options` would apply to every
docker-schema label on the runner.

With the switch off the role removes the helper.

## The owner's decision

**Due before S18a merges. Not made yet.** Plan S18c asks for "the restriction that keeps
pull-request code off that runner", with the measure "a pull-request job cannot select the KVM
label, or the label's runner accepts only the image workflow on the main branch". On this estate
that does not follow from a label, and no run is needed to find out:

- The pool's runners are registered at organisation scope. A workflow file in any repository of
  the organisation, on any branch, can write `runs-on: <the KVM label>`, and a pull request from a
  branch runs the workflow file of that branch. `RELAY_KVM_RUNNER_LABEL` is a plain variable, not
  a secret.
- act_runner has no per-job hook (the role's defaults say so), so the runner cannot refuse a job
  by its ref or event. A check inside the job is worthless: the pull request writes the job.
- `runner` is in the `docker` group, so any job on that VM can pass `/dev/kvm` to a container by
  itself, and can leave state behind that a later main-branch image build runs.

So the restriction is one of two things, and the owner says which. The answer is written in the
runner's `host_vars` as `gitea_runner_kvm_isolation`, which has no default: the play fails on a
KVM host that does not state it.

| | `dedicated` | `shared-unsigned` |
| --- | --- | --- |
| What it is | The enforcing answer | The plan's fallback, chosen on purpose |
| The runner | A runner VM of its own that carries **only** the KVM label | A pool runner with the KVM label added (`ci-runner-1`) |
| Its registration | At **repository scope**, to a repository only the owner can push a branch to | Organisation scope, as today |
| Pull-request code on that VM | None: no pool job matches its labels, and no other repository can name it | From every repository of the organisation, as root through Docker |
| What the role asserts | `gitea_runner_label` is the KVM label and `gitea_runner_extra_labels` is empty | The KVM label is in `gitea_runner_extra_labels` beside the pool's |
| What the role cannot assert | The scope of the registration, and who may push to that repository. Read back by hand ([Read-back](#read-back), 4) | Nothing more: nothing is enforced |
| S18a | "Runs on the main branch only" holds, by the repository's branch rule | **That measure is not met** and the plan's S18a row drops it |
| S18d | The plan's CI path is open | **Signing is owner-run.** Every image built on this runner is **UNSIGNED** and for S22 to S26 only |
| Costs | A runner VM (capacity: OA6), a repository-scope registration token (a credential: OA2), and a repository whose branch rule the owner sets | None now |

What `dedicated` still leaves: the helper is not a boundary on that VM either, and the image
workflow's own repository is the one whose branch rule matters. What `shared-unsigned` still
leaves, beyond the table: the dev-worker's comparison of the digest with "the main-branch run"
does not detect a runner that an earlier pull-request job altered. Two builds on two runners with
equal digests would; that needs a second KVM runner and is not planned.

Either way, "a job on any other label has no `/dev/kvm`" holds only in the weak sense. The job's
own user cannot open the device (mode `0660`, `runner` not in `kvm`). A container the job starts
by itself can, on every pool runner, today and after this change. The probe workflow prints that
as `docker-reach=yes` rather than hiding it.

Whether Gitea 1.26 has a control this draft does not know of was **not verified**. The negative
run in [Read-back](#read-back) is kept as a record of what the forge does. It does not make the
decision: with `shared-unsigned` its expected result is that the job runs.

Corrections this decision needs in the plan (relay repository; not made by this draft):
`plan.md`'s measured-facts row for runner KVM and OR item 6 say "`ubuntu` is not in group `kvm`"
and "jobs run in containers". The repository says the job user is `runner` and the labels are
host-mode ([What was found in the repository](#what-was-found-in-the-repository)). With
`shared-unsigned`, the S18a row loses "runs on the main branch only" and the S18c and S18d rows
state the fallback as chosen.

## Preconditions

- **OA1 answered**: the owner has said where this Ansible apply runs from. Never a dev-worker or
  CI.
- The pull request with the role change is merged, and its `runner-scripts` and `script-tests`
  runs are green.
- **[The owner's decision](#the-owners-decision) is recorded** on relay #1051 and in the pull
  request of step 1: `dedicated` or `shared-unsigned`. With `dedicated`, the runner VM exists
  (OA6), the owner has made the repository-scope registration token (OA2) and has set who may push
  to that repository; none of that is in this runbook.
- The operator has chosen **one** runner and **one** label name. `ci-runner-1` is the only runner
  whose `/dev/kvm` was read (2026-12-25, `crw-rw---- root:kvm`); it also keeps the dsh validator
  pin container, which this change does not touch. It is the runner for `shared-unsigned` only: a
  registration is made once, so a pool runner does not become a repository-scope one. The label is
  a plain name (lowercase letters, digits, inner dashes) that no other runner carries.
- The change is announced. The converge restarts act_runner on that one runner once. The restart
  waits for a job in flight (up to `gitea_runner_shutdown_timeout_min`, 275 min) and the play does
  not wait for it.
- The forge shows **no running task** on that runner (Site Administration → Actions → Runners),
  as under "Changing the set" in `docs/runbooks/ci-runners.md`. Converge with the runner running;
  do not stop it first.

This change touches one CI runner VM. It touches no Proxmox host, no firewall, no SDN object, no
control-plane node and no storage, so the plan's dead-man timer and its quorum, etcd and NFS
checks have nothing to guard here. The worst case is one runner out of the pool until it is
converged back.

## Apply

`<runner>` is the chosen runner, `<label>` the chosen name.

### Step 0. Read the runner (read-only)

On `<runner>`:

```bash
stat -c '%n %F mode=%a owner=%U group=%G' /dev/kvm
id runner
grep -c -E '\b(svm|vmx)\b' /proc/cpuinfo
systemctl is-active gitea-act-runner.service
sed -n '/^  labels:/,/^$/p' /home/runner/act-runner/config.yaml
```

Proceed only if: `/dev/kvm character special file mode=660 owner=root group=kvm`; `id runner`
lists `docker` and **not** `kvm`; the CPU-flag count is above 0; the service is `active`; the
labels are the runner's current ones, all ending in `:host`. If `runner` is in `kvm`, or the mode
is wider than 660, stop and tell the owner: the role would refuse anyway.

### Step 1. The enabling change (its own pull request)

In `ansible/host_vars/<runner>.yml`, as the owner decided.

**`shared-unsigned`**: append the label to the runner's existing list and add three lines. For
`ci-runner-1`, whose list is `[workbricks-pr]` today:

```yaml
# The agent VM image build (relay VM provider plan, S18c): docs/runbooks/relay-agent-vm-kvm-runner.md.
# Owner decision <date, link>: shared-unsigned. Images built here are UNSIGNED, for S22 to S26 only.
gitea_runner_kvm_enabled: true
gitea_runner_kvm_label: <label>
gitea_runner_kvm_isolation: shared-unsigned
gitea_runner_extra_labels: [workbricks-pr, <label>]
```

Keep the runner's other labels: replacing the list would take it out of `workbricks-pr`.

**`dedicated`**: the new runner's file declares the KVM label as its only label:

```yaml
# The agent VM image build (relay VM provider plan, S18c): docs/runbooks/relay-agent-vm-kvm-runner.md.
# Owner decision <date, link>: dedicated. Registered at repository scope to <owner/repository>.
gitea_runner_kvm_enabled: true
gitea_runner_kvm_label: <label>
gitea_runner_kvm_isolation: dedicated
gitea_runner_label: <label>
gitea_runner_extra_labels: []
```

Its registration token is the repository's, not the organisation's, and reaches the play the way
the owner decides with OA2; it is never written in `host_vars`. The role registers with whatever
token it is given and cannot see its scope: [Read-back](#read-back), 4, is the check.

`scripts/tests/test_gitea_runner_kvm.py` fails the pull request if a second runner has the
switch on, if `gitea_runner_kvm_isolation` is missing or the labels do not fit it, or if a group
file sets any of the three.

**Read-back:** that pull request's `script-tests` and `runner-scripts` runs are green.

### Step 2. Dry run on the one runner

From the place OA1 names, in the ailab checkout at the merged commit:

```bash
cd ansible && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
  ansible-playbook gitea-runners.yml --limit <runner> --check --diff
```

**Read-back:** the play ends with `failed=0`. The KVM tasks from "Assert the KVM helper path"
to "Assert the runner user is not in the KVM device's group" report `ok` (of the two asserts
named "a dedicated KVM runner" and "a shared KVM runner", one is `ok` and the other skipped);
"Install the KVM
job-container helper" and "Lay down act_runner config.yaml" report `changed`, "Remove the KVM
job-container helper where KVM is off" is skipped, and the diff of
`config.yaml` is exactly one added line, `- "<label>:host"`. Any other changed task is drift on
that runner from an earlier role change: read it before going on, since step 3 applies it too.
If an assert fails, nothing was changed; fix what it names and repeat.

### Step 3. Apply on the one runner

Check the forge again for a running task on `<runner>`, then the same command without
`--check --diff`:

```bash
cd ansible && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
  ansible-playbook gitea-runners.yml --limit <runner>
```

**Read-back**, on `<runner>`:

```bash
ls -l /usr/local/bin/gitea-runner-kvm-run                      # -rwxr-xr-x root root
grep -n '"<label>:host"' /home/runner/act-runner/config.yaml   # one line
id runner                                                      # still no kvm
journalctl -u gitea-act-runner.service -n 30 --no-pager        # "declare successfully" with <label> in the list
```

and in the forge, the runner's row lists `<label>` beside its other labels and is `idle` or
running a job. If the journal shows `shutdown initiated, waiting … for running jobs`, a job
landed before the restart: wait for it; the new labels come with the next start.

A second run of step 2's command must report `changed=0` for the role.

### Step 4. Tell the workflows the name

Set the repository variable `RELAY_KVM_RUNNER_LABEL` to `<label>` on `cchifor/ailab` (Settings →
Actions → Variables). It is not a secret. Until it is set, the probe's KVM job and the image
build name a label no runner carries and wait; they cannot land on another runner.

**Read-back:** the variable is listed with the value `<label>`.

## Read-back

These runs are the stage's success measure. Link all of them in the pull request of step 1.

1. **Positive.** Actions → `relay-kvm-runner-probe` → Run workflow, on `main`. Job `kvm-label`
   must be green, name `<runner>` in its first step, and print `kvm-ok`.
2. **Other label.** In the same run, job `other-label` must be green and print
   `direct-open=refused`. Record its last line as it is: `docker-reach=yes` is the expected
   result on a pool runner ([The owner's decision](#the-owners-decision));
   `docker-reach=no-device` means the job landed on a runner without the device.
3. **Negative, from a pull request.** On a throwaway branch of `cchifor/ailab`, add one file:

   ```yaml
   # .gitea/workflows/zz-kvm-label-negative.yaml  (never merge)
   name: zz-kvm-label-negative
   on:
     pull_request:
   jobs:
     reach:
       runs-on: <label>
       timeout-minutes: 5
       steps:
         - run: echo "reached=$(hostname) event=$GITHUB_EVENT_NAME ref=$GITHUB_REF"
   ```

   Open the pull request and watch the job for ten minutes.
   - The job **runs** and prints `reached=<runner>`: Gitea Actions does not keep pull-request
     code off the label. Write that in the pull request of step 1 and on relay #1051; S18d takes
     the owner-run fallback.
   - The job is **never picked up** while the runner is idle: record the forge setting that
     caused it, and repeat once with the runner's row open to confirm it was idle. Only then is
     the restriction shown.

   Close the pull request and delete the branch either way.

   This run records what the forge does. It does not choose between the two answers of
   [The owner's decision](#the-owners-decision): with `shared-unsigned` the job is expected to
   run, and with `dedicated` the same file in **another** repository of the organisation is the
   test, and must never be picked up.
4. **`dedicated` only: the scope.** In the forge, the runner is listed under the repository's
   Settings, Actions, Runners, and **not** under the organisation's or the site's runner list;
   its labels are `<label>` and nothing else; and the repository's branch protection shows who
   may push. Record the three screens. A runner that shows up in the organisation's list was
   registered with the wrong token: remove it there, delete
   `/home/runner/act-runner/.runner` on the VM, and register again with the repository's token.

## Rollback

1. Clear the repository variable `RELAY_KVM_RUNNER_LABEL`, so no workflow names the label.
   **Read-back:** it is no longer listed. A queued job that already named `<label>` waits; cancel
   it.
2. Revert the host_vars change of step 1 (one pull request): the two `gitea_runner_kvm_*` lines
   go and the label leaves `gitea_runner_extra_labels`.
3. With no running task on `<runner>`, run step 2's dry run, then step 3's command.
   **Read-back:** the dry run shows the helper removed and one line gone from `config.yaml`;
   after the apply, `ls /usr/local/bin/gitea-runner-kvm-run` says no such file, `config.yaml` has
   no `<label>` line, and the forge's runner row no longer lists it after the restart.

Nothing else was changed by the apply: no group membership, no device mode, no package. If the
runner misbehaves after the restart for another reason, `docs/runbooks/ci-runners.md`
"Troubleshooting" applies as for any converge.

Setting `gitea_runner_kvm_enabled: false` alone is refused by the role while
`gitea_runner_kvm_label` is still set and still in the list; remove the label from the list in
the same change.

## For S18a and S18d

- The image build job uses `runs-on: ${{ vars.RELAY_KVM_RUNNER_LABEL || 'relay-kvm-runner-label-unset' }}`
  and starts its build container through `gitea-runner-kvm-run`. It must not fall back to the
  pool label: `scripts/tests/test_gitea_runner_kvm.py` checks that for the probe and S18a should
  add its own workflow to that check.
- The helper passes only the options of its allow list ([What the change does](#what-the-change-does)):
  the environment, the working directory, a name, a user, CPU and memory limits, `--network none`
  or `bridge`, and volumes under the job's workspace or temp directory. A build that needs more
  changes the helper in a pull request, where the review shows it.
- The helper's `--group-add` is what lets a non-root user in the image open the device. Root in
  the container opens it without.
- S18d follows [The owner's decision](#the-owners-decision): with `shared-unsigned` the signing
  step is owner-run and every image from this runner is UNSIGNED until then; with `dedicated` the
  plan's path is open.

## Checks

Offline, no runner and no network:

```bash
bash ansible/roles/gitea_runner/tests/test-kvm-run.sh
python3 -m unittest discover -s scripts/tests -p "test_gitea_runner_kvm.py" -v
```

The first runs in `runner-scripts.yaml` and in `just test-gitea-runner`, the second in
`script-tests.yaml`, on every pull request that touches the role.

## What is not proved

- That Docker creates the device node in the container with the host's group and mode, so that
  uid 65534 with `--group-add` can open it. The positive run shows it or fails.
- That `/dev/kvm` on the chosen runner is usable for a guest, beyond being openable. S18a's first
  build shows it.
- What Gitea 1.26 does with a pull-request job that names the label. The negative run shows it.
- That every other runner has the device at mode 660 with `runner` outside `kvm`. Only
  `ci-runner-1` was read, and only for the device.
- `ansible-lint`, `yamllint` and `shellcheck` were not available where this was drafted; the role
  was not syntax-checked by Ansible. Step 2's dry run is the first time Ansible parses it.
- On Windows the helper test reports one case as NOT RUN (a symbolic link that leaves the
  workspace); `runner-scripts.yaml` sets `REQUIRE_SYMLINK=1`, so in CI that case must run.
