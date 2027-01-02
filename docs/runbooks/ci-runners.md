# Runbook — self-hosted GitHub Actions runners (Proxmox)

5 ephemeral runner VMs (2 on node1/node2, 1 on node3) joining the `cchifor/platform` **`self-hosted-hv`** pool.
See ADR 0013. IaC: `kubernetes/infra/runners/` (VMs) + `ansible/roles/github_runner/` (config).

| | |
|---|---|
| VMs | `ci-runner-1..5` — vmid 4101-4105, **2 on node1/node2, 1 on node3** (ci-runner-6 reserved .19), consecutive IPs .14-.18, 8 vCPU / 24 GiB / 120 GiB each |
| Memory | balloon **12-24 GiB** (floor 12 GiB so host RAM pressure can't starve a running job — see #620) + 8 GiB guest swap (`swappiness=10`) |
| OS | Ubuntu 24.04 cloud image (cloud-init: static IP + `ubuntu` user + the ansible SSH key) |
| Label | `self-hosted-hv` (repo var `RUNNER_LABEL`; workflows use `runs-on: ${{ vars.RUNNER_LABEL }}`) |
| Registration | Ephemeral, GitHub App auth → `ephem-<host>-<epoch>-<8hex>`, one job per cycle |
| Toolchain | Docker CE + Compose v2.31.0 + Buildx, uv, k6, Node 20, plus the system packages jobs expect (`github_runner_ci_job_packages`: Playwright's browser libraries for jobs that run Playwright on the host, build-essential, postgresql-client, ffmpeg, …) |

## Naming, pools and monitoring

*(2026-12-27. The rest of this runbook predates it in places; where they differ, this section wins.)*

**Two pools, two names.** Every Gitea Actions runner of the estate belongs to one of them:

| | `ci-runner` pool | `cloud-ci` pool |
|---|---|---|
| Members | `ci-runner-N`, 24/7 | `cloud-ci-N`, opportunistic: powered off by cloud-power when its Auto OFF is enabled (ADR 0032). Auto OFF has been disabled since 2026-12-21, and the owner keeps it so (2026-12-27), so the pool runs 24/7 for now |
| Where | ai-node1..3 (this cluster) | cloud1..3 (the cloudlab cluster) |
| VMs (OpenTofu) | `kubernetes/infra/runners/` (no recipe; one runner per apply, from its saved plan: `tofu -chdir=kubernetes/infra/runners plan -target=<that runner's addresses> -out=<name>.tfplan`, read all of it, then `tofu -chdir=kubernetes/infra/runners apply <name>.tfplan`, §3 below and `docs/runbooks/dev-workers.md`, "VLAN move (C1)", steps 6 and 7; the state is on dev-worker-4 since 2026-12-27, see CLAUDE.md) | `../cloudlab/kubernetes/infra/ci-runners/` (one runner per apply, from its saved plan: cloudlab `just ci-runners-plan <name>` saves that runner's plan and shows it, read all of it, then `just ci-runners-apply <name>` applies only that saved plan, and refuses it once it is stale; the state is on dev-worker-4 since 2026-12-27) |
| Configure + register (Ansible) | `just runners` (base toolchain), then `just gitea-runners` | `just cloud-ci` (`just cloud-runners` is its old name, kept as an alias) |
| Inventory group | `github_runners` + `gitea_runners` | `cloud_gitea_runners` |
| Prometheus scrape job | `ci-runner-node` (`ci-runners-node.yaml`) | `ci-runner-cloud` (`ci-runners-cloud.yaml`) |
| Alerts | `CIRunner*` (`ci-runners-rules.yaml`) | `CloudCIRunner*` (`ci-runners-cloud-rules.yaml`, gated on the cloud host being up) |
| Both pools | Gitea-side status: `ci-runners-gitea-rules.yaml`. Dashboards: "AI Lab Fleet", row "CI Runners", and "CI Runners" (every runner, its Gitea status, the queue) | |
| vmid | 4100 + N | 6100 + N |

**One name per runner, everywhere.** A runner's name is `<pool>-<N>` and it is the same string as:
the Proxmox VM name, the guest hostname, the Ansible inventory host, the Gitea runner name
(`gitea_runner_name` defaults to `inventory_hostname`), the `hostname:` of its address in the scrape
Endpoints (copied into the Prometheus label `nodename`), and so the Grafana legend and every alert.
The alert rules join Gitea's view to the VM's on that name, so a mismatch is not cosmetic:
`CIRunnerTargetNameMismatch` fires when a host reports another name than its Endpoints entry declares,
`CIRunnerTargetUnnamed` when an address has no `hostname:`. A number is never reused: `ci-runner-7` and
`-8` are retired, `ci-runner-10` and `cloud-ci-9` were retired on 2026-12-27 (owner), and a rebuilt
runner keeps its name (a Gitea rename means a new registration).

**`cloud-ci`, not "cloud runners".** The pool and its members are `cloud-ci`. The recipe that configures
them is `just cloud-ci` / `just ping-cloud-ci`; the old `cloud-runners` names remain as aliases. These
keep their names on purpose, because renaming them buys nothing and costs state or history:
cloudlab's module directory `kubernetes/infra/ci-runners` and its `ci-runners-*` recipes (the module's
local state lives in that directory, and on cloudlab these are its only runners), the tofu `for_each`
keys (a key change is a destroy and re-create of the VM), the Gitea registrations (a rename is a new
runner id, which breaks the rerun watchdog's loss correlation), the inventory group `cloud_gitea_runners`
and the playbook `ansible/cloud-runners.yml` (internal; the recipe is the entry point), and the
Prometheus job `ci-runner-cloud` (a new job name splits every series' history).

**Adding a runner** (either pool), in one change where the repo allows:
1. Allocate the address in `docs/network-plan.md`; add the VM to its tofu map under its name; plan that one VM
   into a saved plan, read it, and apply that file (§3 here; cloudlab `just ci-runners-plan <name>`, then
   `just ci-runners-apply <name>`).
2. Add it to the inventory group under the same name; converge (`just gitea-runners` or `just cloud-ci -l <name>`).
3. Add its address with `hostname: <name>` to `ci-runners-node.yaml` or `ci-runners-cloud.yaml`. Skipping
   this leaves a runner that takes jobs with no node alerts and no panel: `CIRunnerUnmonitored` fires
   after 30 minutes.

**Taking a runner out.** Retire: destroy the VM, remove its address, and delete its Gitea registration
(otherwise `CIRunnerOrphanRegistration`). Quarantine (out for now, coming back): stop the VM with
`started = false`, remove the address, keep the registration, and add the runner with its reason to
`ci_runner:quarantined` in `ci-runners-gitea-rules.yaml`. Nobody is quarantined today. The last was
`cloud-ci-9`, out since 2026-11-17 with bad RAM on cloud2 (ailab#1824, cloudlab#69) and retired on 2026-12-27:
its VM 6109 was destroyed and its Gitea registration (id 93) deleted, and its entry left the list.
`CIRunnerQuarantinedOnline` fires if a quarantined runner polls Gitea again.

**Only org runners are watched.** ci-rerun-watchdog lists the org's runners, so a repo-scoped or
instance-level runner is invisible to every alert below, and nothing here says which host it runs on.
Register runners at the org level. On 2026-12-27 the audit found `dsh-conductor-ci-runner-1` (repo-scoped to
cchifor/dsh-team-conductor) only by its registration: it was a second act_runner unit,
`gitea-dsh-runner.service`, on ci-runner-1. The owner deleted the registration at 10:20Z, and the unit
was stopped and disabled with no job running (its files are kept).

**Stale-runner alerts** (`ci-runners-gitea-rules.yaml`, from Gitea's view, published by ci-rerun-watchdog,
the one service whose token may list org runners): `CIRunnerOfflineInGitea` (VM up, daemon not polling),
`CIRunnerNotRegisteredInGitea`, `CIRunnerUnmonitored`, `CIRunnerIdleWhileJobsQueued` (polls but takes
no work), `CIRunnerJobStuck` (one job past the 4h30m cap), `CIRunnerPausedPastDeadline` (paused,
idle, VM up, past its resume deadline: a warning on the phone, critical 4 hours later),
`CIRunnerPauseRecordUnused`, `CIRunnerDuplicateRegistration`, `CIRunnerOrphanRegistration`,
`CIRunnerQuarantinedOnline`, `CIJobsQueuedNoRunnerCanTake`, `CIRunnerPoolDown` (critical: jobs wait and
no runner is online), and `CIRunnerStatusStale` / `CIRunnerStatusMissing` for the input itself. None fires on a planned OFF of the
cloud pool, and none reads a time of day: they key on what is up, so they stay right whether or not
cloud-power's Auto OFF is enabled (it has been disabled since 2026-12-21). The file's header says why,
rule by rule. A cloudlab host under ADR 0032's 30 GiB MemAvailable floor is `CloudHostMemoryUnderFloor`
(`ci-runners-cloud-rules.yaml`).

**Pausing a runner on purpose** (2027-01-01). A pause has a resume deadline: by default 4 hours after the
watchdog first saw it, after which `CIRunnerPausedPastDeadline` pages. A runner kept paused with its VM
running gets an entry in `ci_runner:pause_review_timestamp_seconds` (`ci-runners-gitea-rules.yaml`): the
reason, who decided, and a review date, which is then its deadline. Resuming it = resume in Gitea and
delete the entry in the same change. ci-runner-9 has one (ai-node3 runs hot; review 2027-01-15).

**Scheduled runs of a default branch** page too: `CIScheduledRunFailed` (`ci-rerun-watchdog-rules.yaml`)
when the newest finished scheduled run of a workflow in the watchdog's `SCHEDULED_WORKFLOWS`
(`kubernetes/apps/apps/ci-rerun-watchdog/deployment.yaml`) is red or cancelled, because Gitea posts no
commit status for a scheduled run. Listed: platform `ci.yml`, `contract.yml`, `airlock-e2e.yml`,
`live-ailab-e2e.yml`, `live-provider-connections.yml`, `live-tenant-reaper.yml`, and workbricks
`release-publish.yml`. A workflow joins when its newest finished scheduled run is green, it runs at least
daily, and no push can cancel its scheduled run; a red one joins in the PR that makes it green.

## 1. Create the GitHub App (one-time)
1. GitHub → Settings → Developer settings → **GitHub Apps → New GitHub App**. Name it (e.g.
   `ailab-ci-runners`). Webhook: **uncheck Active**. Permissions → **Repository**:
   **Administration: Read & write** (to mint runner registration tokens) + **Metadata: Read-only**.
   No other permissions, no org/account perms.
2. Create the App. Note the **App ID**. Generate a **private key** → downloads a `.pem`.
3. **Install** the App on **only** `cchifor/platform` (Install App → Only select repositories). Open
   the installation; its URL ends in `/installations/<INSTALLATION_ID>` — note the installation ID.

## 2. Provide the credentials
- Non-secret IDs → `ansible/group_vars/github_runners.yml`: set `github_runner_app_id` and
  `github_runner_app_installation_id` (replace `CHANGE_ME`).
- Secret key → copy the example, paste the `.pem`, encrypt in place:
  ```bash
  cp ansible/secrets/github-runner.sops.yaml.example ansible/secrets/github-runner.sops.yaml
  # paste the .pem into github_app_private_key, then:
  SOPS_AGE_KEY_FILE=kubernetes/infra/_out/age.agekey \
    sops --encrypt --in-place ansible/secrets/github-runner.sops.yaml
  # confirm it shows ENC[...] before committing — NEVER commit the key in plaintext
  ```

## 3. Create the VMs (OpenTofu)
Prereq: the `qnap-nfs` datastore must have the **import** content type enabled (Datacenter → Storage
→ qnap-nfs → Content). The module downloads the Ubuntu cloud image (qcow2) into `import/` and the VM
disks `import_from` it — PVE rejects importing from an `iso`-typed source, and the file must end in
`.qcow2`/`.raw` (not `.img`). Enable it via the UI, or:
`pvesm set qnap-nfs --content backup,vztmpl,iso,images,import`.

**One runner per apply, from its saved plan; never a bare `tofu apply`.** No recipe covers this module (`just
runners` is the Ansible step in §4). A runner is on `Lab` only once its name is in `lab_vlan_guests` (`lab-vlan.tf`; C1,
`docs/runbooks/dev-workers.md`, "VLAN move (C1)"): every other entry is its Home values, so a plan changes no unmoved
runner's network, and a runner's move is its list PR, then this saved plan. Run it from the checkout that holds the state
(dev-worker-4 since 2026-12-27; `docs/runbooks/dev-workers.md`, "State and known plan lines"). Plan the one runner into
a file, read all of it, and apply that file straight after: for a new runner, its VM and its
`terraform_data.enable_guest_agent` step (and the image download, once); for one that exists, only its change, and
no `vlan_id` line unless the plan is that runner's own move (any other, do not apply). If the apply fails or is
interrupted, delete the file, plan again and read that before any retry.
```bash
cd kubernetes/infra/runners
cp terraform.tfvars.example terraform.tfvars   # set pve_api_token + runner_ssh_public_key
tofu init
tofu plan                                      # the whole module: read only, never applied
N='<name>'                                     # the one runner: its key in runner_nodes, e.g. ci-runner-2
tofu plan -target="proxmox_virtual_environment_vm.runner[\"$N\"]" \
  -target="terraform_data.enable_guest_agent[\"$N\"]" -out="$N.tfplan"
tofu show "$N.tfplan"                          # read all of it: that runner's create or change, nothing else
tofu apply "$N.tfplan"                         # that saved plan only (a create downloads the Ubuntu image once)
rm "$N.tfplan"
tofu output runner_vms
```

## 4. Configure + register (Ansible)
Prereqs on the control node (WSL): `ansible-galaxy collection install -r ansible/requirements.yml -p
ansible/collections` (adds `community.sops`), plus `sops` + the age key.

**QEMU guest agent — now codified.** VMs are created with the agent disabled (so `tofu apply` doesn't
hang on an agent that isn't installed yet), then `terraform_data.enable_guest_agent`
(`kubernetes/infra/runners/guest-agent.tf`) enables it via the **PVE API** (same api_token, no SSH) and
cold-reboots to attach the virtio-serial channel — no manual step in the normal flow. It's
`on_failure = continue`, so if that API call is skipped (e.g. applied from a shell without `sh`+`curl`),
fall back to the manual step on the VM's Proxmox host: `qm set <vmid> --agent enabled=1 && qm reboot
<vmid>`. (`agent` is in the tofu module's `ignore_changes`, so the enable isn't reverted on re-apply.)
```bash
just ping-runners   # SSH reachability (ansible_user=ubuntu)
just runners        # installs Docker/toolchain + the ported runner contract, registers ephemerally
```

## 5. Verify
- **Registered:** GitHub → `cchifor/platform` → Settings → Actions → Runners → `self-hosted-hv` shows
  `ephem-ci-runner-{1..5}-…` **Idle** (Proxmox-only pool; the legacy Hyper-V runners are retired — §6).
- **Canary:** Actions → **Runner pool health** → Run workflow. Re-run until it lands on a `ci-runner-N`
  host (check the "Runner identity" step); it asserts the `ephem-*` name, `memory.max == 10G`, the
  wrapper, the hook env, **and (2026-07-01) that `~/.docker` is runner-owned + `docker buildx build`
  works** — the buildx self-heal regression gate (cchifor/platform#682).
- **On a VM:**
  ```bash
  ssh ubuntu@192.168.0.14 'systemctl status actions.runner.cchifor-platform.service --no-pager; \
    docker compose version; docker buildx version; uv --version; k6 version; \
    systemctl show -p Environment -p ExecStartPre actions.runner.cchifor-platform.service'
  ```
  Expect the service active, Compose **v2.31.0**, the `ACTIONS_RUNNER_HOOK_JOB_STARTED` env + the
  `runner-reclaim.sh` `ExecStartPre`.
- **Real job:** open a PR on `cchifor/platform`; confirm `e2e`/`build` land on a Proxmox runner with no
  `EACCES … .hatchet-config` checkout flake.
- **Metrics:** the VMs appear as `job=ci-runner-node` scrape targets in Prometheus (CI load on the
  dashboards).
- **Alerts:** `kubernetes/apps/infrastructure/monitoring/ci-runners-rules.yaml` (PrometheusRule
  `ci-runners`, routed to ntfy via Alertmanager): **CIRunnerNodeDown** (VM/exporter down 10m),
  **CIRunnerDiskFilling** + **CIRunnerDiskWillFillSoon** (root fs <12% / projected to fill in 4h),
  **CIRunnerLowMemory** + **CIRunnerSwapPressure** (#620 precursors), **CIRunnerDockerConfigRootOwned**
  (the buildx self-heal regressed). The last is fed by a health beacon that `runner-reclaim.sh` writes to
  node_exporter's textfile collector (`/var/lib/prometheus/node-exporter/runner_health.prom`) — enabled
  for the runner group only via `node_exporter_extra_args` in `group_vars/github_runners.yml`.

## 6. Hyper-V pool — RETIRED (2026-06-16)
The legacy 4-runner Multipass/Hyper-V pool on `BEAST` was drained: its runner services stopped, and the
`ephem-hv-runner-*` registrations removed from GitHub. The `self-hosted-hv` pool is now the **5 Proxmox
runners only** (no `RUNNER_LABEL`/workflow change). The powered-off Multipass VMs on `BEAST` can be purged
to reclaim disk when convenient: `multipass delete --purge hv-runner-{1..4}` (irreversible).

## 7. Gitea Actions runner pool (act_runner — forge migration, ADR 0017)
Second pool on the **same VMs** for the Gitea master forge (`git.chifor.me`). `act_runner` (persistent
daemon, **HOST mode**) runs **alongside** the GitHub agent during the bake-in. IaC:
`ansible/roles/gitea_runner/` + `ansible/gitea-runners.yml`. Pool = **all 5 VMs** (`gitea_runners`
inventory group: ci-runner-1..5). **ci-runner-3 (node3) was commissioned 2026-07-09** by RETIRING its
dormant GitHub agent — so node3 hosts ONE runner (`capacity: 1`, `MemoryMax=10G`) within the 122b LLM's
headroom, not the two the co-location caveat below warns about. Label **`self-hosted-hv:host`** (host
execution is required — platform workflows host-bind-mount `${{ github.workspace }}` and drive the host
Docker daemon).

**Prereqs (in order):**
1. **Gitea Actions on:** merge the `gitea.yaml` change (Actions + `[storage.actions_s3]`) and let Flux
   reconcile. Create the SOPS secret first: `cp gitea-actions-s3.sops.yaml.example gitea-actions-s3.sops.yaml`,
   fill the versitygw keys, `sops --encrypt --in-place …` (see the file header).
2. **versitygw bucket:** create the `gitea-actions` bucket on the QNAP endpoint (ADR 0010).
3. **Gitea org + repos:** create the org; import repos; enable Actions **per repo** (Settings → Units —
   `DEFAULT_REPO_UNITS` only affects *new* repos, go-gitea #23724).
4. **Org Actions vars/secrets:** set variables `RUNNER_LABEL=self-hosted-hv` **and
   `STATIC_RUNNER_LABEL=self-hosted-hv`** (+ `DOCKERHUB_USER`) — `contract.yml` routes PR micro-jobs to
   `STATIC_RUNNER_LABEL || ubuntu-latest`, and `ubuntu-latest` has NO Gitea runner (jobs would hang).
   Secrets `REGISTRY_USERNAME`/`REGISTRY_PASSWORD`/`SOPS_AGE_KEY`/`OPENAI_API_KEY`/`DOCKERHUB_TOKEN` at
   org scope. `GITHUB_TOKEN` is auto-aliased to `GITEA_TOKEN` in jobs.
5. **Gitea branch protection:** required-check contexts use Gitea's format
   **`<workflow name> / <job> (pull_request)`** (globs), e.g. `CI / ci-gate*`, `E2E Preflight / preflight*`,
   `E2E Tests / smoke*`, `Contract Tests / contract-gate*` — NOT the bare GitHub job names.

**Provide the runner token + configure:**
```bash
# Org runner-registration token: git.chifor.me/org/<org>/settings/actions/runners -> "Create new Runner"
cp ansible/secrets/gitea-runner.sops.yaml.example ansible/secrets/gitea-runner.sops.yaml
# paste the token into gitea_runner_registration_token, then:
SOPS_AGE_KEY_FILE=kubernetes/infra/_out/age.agekey \
  sops --encrypt --in-place ansible/secrets/gitea-runner.sops.yaml   # confirm ENC[...]
just runners          # FIRST — installs Docker/toolchain + the `runner` user (gitea_runner depends on it)
just gitea-runners    # installs act_runner + registers the daemon on node1/node2
```

**Verify:**
- Gitea → org → Settings → Actions → Runners: `ci-runner-1..5` **Online**, label `self-hosted-hv` (host).
  API: `curl -u <admin> https://git.chifor.me/api/v1/orgs/cchifor/actions/runners`.
- On a VM: `ssh ubuntu@192.168.0.14 'systemctl status gitea-act-runner.service --no-pager'` (active) —
  note **both** `gitea-act-runner.service` and `actions.runner.cchifor-platform.service` run here.
- Real job: push a branch to a Gitea repo with a workflow; confirm it lands on an `act-*` runner and
  artifacts appear under the `gitea-actions` bucket.

**Capacity caveat (bake-in):** each daemon is `capacity: 1` with a systemd `MemoryMax=10G`; co-located
with the GitHub 10G runner that's ~20G on a 24 GiB VM. The `heavy-compose-stack` concurrency throttle is
**per-forge** and won't coordinate a GitHub e2e stack with a Gitea e2e stack on the same VM — keep heavy
e2e off one side during the bake-in (platform#620 double-heavyweight OOM).

**Day-2 (Gitea pool):** version bump = set `gitea_runner_version` → `just gitea-runners`. Re-register =
delete `/home/runner/act-runner/.runner` on the VM → `just gitea-runners`. Retire (post-cutover) =
`systemctl disable --now gitea-act-runner` or flip `gitea_runner_enabled: false`.

**Maintenance automation (act_runner has NO per-job hook — the `gitea_runner` role ships two idle-guarded timers):**
- **Workspace reclaim** (`gitea-runner-reclaim.sh`, `.timer` every 5s + a daemon `ExecStartPre`): act_runner
  REUSES the per-repo host workspace across jobs; job containers leave root-owned artifact dirs until a new
  job can't `chdir` into its cwd and dies at its first step with the MISLEADING
  `fork/exec /usr/bin/bash: no such file or directory` (bash exists — the cwd is inaccessible). The reclaim
  removes the artifact subdirs (never the checkout) + chown-heals; idle-guarded so it never touches a live job.
- **Docker/storage cleanup** (`gitea-runner-cleanup.sh`, `.timer` 15min): CI compose stacks accumulate tens
  of GB on the SHARED Docker daemon — **build cache 10-33 GB/runner + stale images** — until the disk fills
  and CI breaks (**ci-runner-2 hit 100%**). Prunes build cache + unused images + stopped/stale-running
  containers + orphaned networks, with disk-pressure escalation. Retention starts at **24h**, tightens to
  **6h at ≥75%** disk, and is **5h at ≥92%** (plus an actcache trim). The 5h floor protects jobs up to
  the 4h30m timeout. If disk use is still **≥75% and <88%** after cleanup and no peer services are
  configured, the same tick confirms idle, stops act_runner and verifies the stop before pruning unused
  images last pulled or tagged locally over **2h** ago. Set `gitea_runner_cleanup_idle_until_sec` to 0
  or an empty string to disable this sweep quietly. It restarts only a runner it stopped and tracks
  its own cooldown in `idle_sweep_last`, independent of the busy drain. The next attempt waits one
  `gitea_runner_cleanup_hold_cooldown_sec` interval (1h by default), or four intervals (4h) if the
  last idle sweep freed zero percentage points. In this disk range the cleanup logs why it skips
  an enabled sweep, including the seconds left on either wait.

  With `gitea_runner_shutdown_timeout_min` at 275 minutes (above the 4h30m job timeout), a stop by
  the dangling-record heal, the Cargo target sweep or the idle image sweep drains a running job
  without cancelling it and hands the wait to the drain if the unit is still `deactivating` when
  the stop returns. A job that slips in after the idle check makes the host busy (#2601). Once the
  unit stops, disk use at or above `HOLD_PCT` (80%) forces unwindowed builder and image prunes
  (`held_force`) and adds one to `held_sweeps_total`. Below that threshold the drain runs the
  windowed sweep and leaves the count unchanged.

  Outside a drain, three operations run without a window. Each requires a confirmed idle gap
  (3 consecutive idle reads, which reduce the risk of a false idle between steps). These are
  `builder prune -af` when the build cache is over its **40 GB cap** at ≥75% (20 GB until 2026-11-17: it
  fired ~3 times a day per runner, 170 full wipes of ~25 GB in 8 days, each followed by cold rebuilds;
  40 is sized for the 250 GB on-prem disks; the cloud runners keep 20 GB through `group_vars/cloud_gitea_runners.yml`
  until their 200 GB disks get a budget check), `image prune -af` at **≥88%**, and
  the dangling-record heal below (`image prune -af`, a dockerd restart, `builder prune -af`). Running
  containers are reaped only past the **5h reap age**, and NEVER the persistent `buildx_buildkit_builder`;
  NO `docker volume prune`; workspaces untouched for 48h are deleted. The idle check covers BOTH the gitea
  and GitHub runners. Only ≥92% prunes through a job the script has seen running, after its idle wait
  failed. The routine windowed prunes take one busy read, so a false idle between steps can still let them
  run during a job. Tunables: `defaults/main.yml` `gitea_runner_cleanup_*` (the source of truth for every
  number above). Leaked buildx builders are measured, never removed, by this script
  (`gitea_runner_buildx_leaked_bytes`); see Troubleshooting, "Leaked buildx builders".
- **Cargo target sweep** (section 6 of the same script, 2026-11-08). workbricks CI keeps
  `CARGO_TARGET_DIR` in the runner's home (`~/.cache/workbricks-ci/<event>/target` and `target-verify`) and
  nothing pruned it. By 2026-11-08 that was 61-84 GB on every runner, over half of it unread for 3 days,
  and the disk-pressure alerts fired on five runners.
  - **What it touches.** Only Cargo target dirs, at most 4 levels below `/home/runner/.cache`.
    - A Cargo target dir is one with a `.rustc_info.json` at its root: Cargo writes one into every
      target dir it uses.
    - Not `CACHEDIR.TAG`: uv writes one too, and Cargo writes it only into a dir it created itself.
      workbricks' `target-verify` is made with `mkdir -p` first, so it has none.
    - Never a toolchain, `CARGO_HOME`, or a module or package cache.
    - Both marker files are always kept.
    - Only on a mount that keeps atime. A root on a `noatime` mount, or one whose options cannot be read,
      is skipped and logged: there, every old file looks unread. All runners are `relatime` (checked
      2026-11-08).
  - **What goes.** At **≥75%** disk, the files no build has read for **72h**; at **≥92%**, for **24h**.
    Then empty dirs older than the same window. Cargo rebuilds whatever is missing (verified on 1.86), so
    the cost is a rebuild. The exception is a build script's `OUT_DIR`. Deleting one of its files alone
    makes the crate that `include!`s it fail at every build, because the build-script run stays fresh
    (workbricks #199). So nothing under `build/` or `incremental/` is ever touched; they are a few
    percent of a target. atime lags a read by up to 24h on these relatime disks, so a file read in the
    last 48h is never removed at the default.
  - **Why it is race-free.** It runs only in a confirmed gap, never on the mid-job path, and only when at
    least 1 GB would go. The runner is held the way the heal holds it: `runner_held` is written first,
    then the runner is stopped with its drain, then the files are deleted, then it is started again.
    `CIRunnerBuildkitHealRunnerHeld` covers a start that never comes.
  - **What it reports.**
    - `target_dirs`, counted whenever a tick runs its sweep, under pressure or not, so a new persistent
      cache shows before it fills a disk. A busy early exit writes only the gate's fields.
    - `target_freed_bytes`.
    - `buildkit_db_bytes` is in every write, the early exits included, so `CIRunnerBuildkitDbLarge`'s
      6h `for` never resets on a busy runner.
    - `journalctl -t gitea-runner-cleanup | grep 'target sweep'`.
  - **Tunables:** `gitea_runner_cleanup_target_*`.
  - The repo should still bound its own cache. This keeps a runner alive when one does not.
- **workbricks push runners** (`workbricks-push` label, ci-runner-3 and ci-runner-6, 2026-11-27).
  - **What.** Those two runners declare a second label, `workbricks-push`, through
    `gitea_runner_extra_labels` in their host_vars.
    - The label exists for workbricks' `ci.yml`, whose `runs-on` names it for the `push` event. That is a
      workbricks change, opened only once the label was live here, so it routes nothing until it merges.
    - Every other job, workbricks' pull requests included, still runs on `self-hosted-hv`, which all
      runners keep.
  - **Why.** workbricks keeps one cache per event (`~/.cache/workbricks-ci/<event>`, so a push to main
    never runs what a pull request wrote). Each event's Cargo target pair is about 34 GiB. Its own
    `scripts/ci/sweep_cache.sh` caps all events together at 45 GiB, so a runner serving both held about
    80 GiB of working set against that cap.
    - When the cap applied, it evicted a target pair, and the next job built it cold: 1,015 GiB evicted
      over 2026-11-24..26 across the fleet, each one rebuilt.
    - When a container was running at the job's start, the cap was skipped, and the cache grew to
      85-91 GiB. That is what kept `CIRunnerDiskPressureSustained` firing.
  - **Effect.** The other runners hold only the pull_request cache, under the cap.
    - Their stale push targets go by age through the Cargo target sweep above (72h unread, on-prem) or by
      workbricks' own least-recently-used cap.
    - **Pull requests get their own label too (2026-11-27).** With only `workbricks-push`, ci-runner-3/-6 still
      took workbricks pull requests, and a replay of 7 days (515 jobs) showed them switching events 6.3/6.5
      times a day - more than before (1.6/1.9), each a cold target pair - and ci-runner-6 stayed in
      `CIRunnerDiskPressureSustained`. So every OTHER runner (ci-runner-1, -2, -4, -5, -9, -10) declares
      `workbricks-pr`, and workbricks' `runs-on` names it for pull requests: the replay gives 0 switches on
      every runner. Only workbricks routes on these labels; every other repo's jobs still use every
      runner through `self-hosted-hv`.
    - **The cloud pool carries `workbricks-pr` too** (`group_vars/cloud_gitea_runners.yml`). The cloud
      runners (cloud-ci-N) also take `self-hosted-hv`, and over the 7 days to 2026-11-27 they ran 98 of
      workbricks' 211 runner-hours (46 %). Without the label, that pull-request work would move onto the six
      on-prem pull-request runners, whose drives are near their rated life. They never carry
      `workbricks-push`. A cloud runner asleep at the converge takes no workbricks pull request until its
      next converge (`just cloud-runners -l cloud-ci-N`), and nothing else changes for it.
    - **Order:** `workbricks-pr` must be live on all six, and on the cloud runners that are awake (converge
      each as under "Changing the set" below:
      with the runner RUNNING and no task in flight, since the label change restarts the daemon; then check
      the forge lists it) BEFORE workbricks' `ci.yml` names it, or its pull requests wait. Keep at least two
      `workbricks-pr` runners on different nodes; removing the label from a runner is safe only while others
      carry it.
  - **One node.** Both push runners are on ai-node3, the least-worn NVMe. While that node is down or in
    maintenance, every workbricks push job waits; pull requests keep running elsewhere.
    - **Fallback:** move a runner on another node from `workbricks-pr` to `workbricks-push`: set its
      `gitea_runner_extra_labels` to `[workbricks-push]` ALONE (replace, do not append - a runner carrying
      both labels takes both events again and brings back the cache switching), then converge as under
      "Changing the set". That takes one runner out of `workbricks-pr`, so the two-nodes rule for the
      pull-request runners above must still hold; move it back when ai-node3 returns.
    - The cost is a cold push cache there: its first push job builds about 34 GiB of targets.
  - **Changing the set.** Edit the two host_vars, converge those runners one at a time while the queue is
    quiet, and check the label in Gitea (Site/Org settings → Actions → Runners) before workbricks' `runs-on`
    relies on it. Removing the label from a runner while workbricks still names it leaves push jobs waiting.
    - **Converge with the runner running; do not stop it first.** The role restarts act_runner once, from its
      handler at the end of the play. That restart drains the job in flight for up to
      `gitea_runner_shutdown_timeout_min` (10 min), and a job still running then is cut off.
    - **Before each converge, check that the forge shows no running task on this runner.** That is the
      authoritative state.
      - In Gitea: Site Administration → Actions → Runners → the runner shows no task in progress.
      - Or read-only on the infra-pg `gitea` database:
        `select id from action_task where status = 6 and runner_id = (select id from action_runner where name = '<runner>' and deleted is null);`
        must return no row (6 = running).
      - A host-side `pgrep -P` of act_runner's children is not enough: a task still being set up has none yet.
      - If a task runs, wait for it to end; do not start the play. A long one, such as a cold workbricks push
        build (about 34 GiB of targets) or a platform e2e job, can outlast the drain.
    - **The check is best-effort.** The play takes minutes, and a new job can still land before the handler
      fires. Watch the drain (`journalctl -u gitea-act-runner -f`: `shutdown initiated, waiting 10m0s for
      running jobs`). Rerun a job it cuts off: the run's failed jobs, through the forge's
      `runs/<id>/rerun-failed-jobs`.
    - **Why not stop it first.** The role's "Enable + start the act_runner daemon" task starts a stopped runner
      again mid-play, with the new labels already declared. It can take a job there, and the handler's restart
      then drains that job.
    - **What happened on 2026-11-27.** ci-runner-3 was stopped in an idle gap, then converged. It took platform
      task 679307 at the start task, and the handler's drain cut it off at 10 min. The job had to be rerun.
- **Bounded /tmp** (ailab#1284; live on a runner only once rolled out, see below): all jobs share one `/tmp`,
  and Ubuntu ages it only after **30 days**
  (`/usr/lib/tmpfiles.d/tmp.conf`). It reached 9-22 GB per runner (`pytest-of-runner`, `node-compile-cache`).
  The role overrides that file by name, re-rendered from the vendor file with only the age changed to **2d**.
  It ages `/tmp/pytest-of-runner` at **6h** and `/tmp/node-compile-cache` at **1d**, and runs
  `systemd-tmpfiles-clean` hourly. Every age stays above the 4h30m job timeout, so nothing a live job created
  or modified can go: tmpfiles also checks ctime, and birth time where the filesystem records it. A cache
  entry a job only READS can go (relatime refreshes atime at most daily, and 24h + 4h30m is over 1d); for the
  node compile cache that costs a recompile, never a wrong result. Check with
  `systemd-tmpfiles --cat-config | grep -E '^[^#]*\s/tmp(/\S+)?\s'` (the effective /tmp lines and ages) and
  `du -sh /tmp`. The cloud runners also lose `/tmp` at every power-off (the `D` boot wipe). Tunables:
  `gitea_runner_tmp_*`. Manual rollout (no Ansible on this control node): install
  `/etc/tmpfiles.d/tmp.conf`, `/etc/tmpfiles.d/gitea-runner-tmp.conf` and
  `/etc/systemd/system/systemd-tmpfiles-clean.timer.d/10-gitea-runner.conf` as the role renders them, then
  `systemctl daemon-reload && systemctl restart systemd-tmpfiles-clean.timer`. Neither touches act_runner.
- **Job-boundary leftover reaper** (`gitea-runner-reap.py`, ailab#1285; runs on the reclaim tick and does
  nothing under ExecStartPre, where act_runner has no MainPID yet; ships in **log** mode). act_runner logs `task <N> repo is <repo>` as a task
  starts, and with capacity 1 the previous task is over by then. So anything CREATED before that line and not
  part of the new job is a leftover of an earlier job. In scope: processes in the runner cgroup,
  containers, and compose or anonymous volumes and networks that nothing references.
  - Examples it found on 2026-10-12: a 58h-old `vite preview --port 4786 --strictPort` chain on
    cloud-ci-13, and `hostexecutor_relay-db` plus 4 anonymous volumes on cloud-ci-8.
  - Membership is decided by creation time, never by process ancestry: a live job's Playwright browsers
    were not descendants of act_runner.
  - Boundary for a pass: `max(task start - 5s, now - (job timeout + 10min))`. The task start is used only
    while that edge is fresh (within 20s); a late edge (first tick after a deploy or reboot) and the
    15-min periodic pass use the timeout term alone.
  - A compose project with any container created since the task start (the current job runs it) is left
    alone. Docker data that is incomplete (a failed or partial inspect, an unparsable timestamp) skips the
    docker part of the pass (`gitea_runner_reap_docker_skipped 1`); nothing is computed from a partial view.
  - Limit, stated plainly: a job that uses an untouched leftover older than the job timeout without
    composing or restarting it (talks to a running container or server over the network) cannot be told
    apart. That is what the adoption probe and the log-mode period are for.
  - **k3d leftovers are removed even in log mode** (ailab#2301, `gitea_runner_reap_k3d_orphans`, default on).
    On 2026-12-12 relay run 185358 was cancelled and its k3d registry `k3d-relay-e2e-reg-185358` stayed Up on
    ci-runner-6 (a cancelled job never runs its teardown). The same boundary decides, and two docker
    snapshots must agree. Only containers k3d made (label `app=k3d` and a `k3d-` name), only whole units (a
    cluster's server, agents, load balancer and tools by `k3d.cluster`, or a registry on its own), with their
    anonymous volumes (`docker rm -f -v`). A unit stays whole if any member was created or restarted since
    the boundary or carries a keep label, or if a member shares a user-defined network (not `bridge`) with
    a container that is not a leftover, by the container's own record or by the network's endpoint list.
    Immediately before the `rm`, each unit (grouped with any leftover unit on its networks, such as a
    cluster and its `--registry-use` registry) is read once more: no member the snapshots did not see, none
    restarted (`StartedAt`, `RestartCount`), no endpoint outside the group on its networks. The race left is
    a job acting in the one or two docker CLI calls between that read and the `rm`; without a lock on
    dockerd it cannot be zero. Journal: `k3d leftover … kept: <why> (final check before removal)`.
    Named volumes (`k3d-<cluster>-images`) and networks are left to the existing prunes. Journal:
    `reap k3d leftover container …`; `last_reaped{kind="container"}` counts them.
    A unit's containers go in ONE `docker rm -f -v <ids>` right after its final check (the docker CLI
    removes the arguments of one `rm` concurrently, so every removal starts within one round trip of the
    check). What was reaped is read from one container listing afterwards, never from the `rm`'s exit
    status or output: an id that is gone counts in `last_reaped`, one still there is logged
    `FAILED (still present: <id>)`, and if the listing itself fails nothing is counted and the journal says
    the outcome is unknown. A half-removed unit is judged afresh, fail closed, on the next tick. The run
    has one deadline, 50 s from its start (the wrapper kills it at 60 s). In `log` mode (every host today),
    EVERY external call (docker,
    journalctl, systemctl, logger) gets what is left of it or is refused, a refusal counting as a failed call
    (nothing is removed on one). A unit is started only with 20 s left (units skipped for that are logged in one
    line), its final check keeps 10 s unspent for the `rm` and the listing (a check that cannot fit is kept as
    `deadline`), the `rm` gets what is left minus 5 s for the listing (`deadline` if that is under 5 s), the
    ordinary removals stop at the same deadline, and the optional adoption probe is skipped with under 5 s left,
    leaving the last 10 s for the log lines, the state file and the beacon. If the wrapper still kills the run, no
    `rm` has started during a final check, dockerd finishes an `rm` already in flight, and the next tick
    re-snapshots and judges what is left afresh. A unit of more than 50 containers (one `docker rm` removes at
    most 50 at once) is kept whole as `too_large`, never removed in pieces. The bound does NOT yet hold in
    `enforce`: the process step's 10 s TERM wait is not budgeted, and a failed journal read counts as "no task
    seen", which empties the compose project veto. Both are in ailab#2346, which must close before any host
    is switched to `enforce`.
    Every container k3d owns (label `app=k3d` or any `k3d.cluster` label, whatever its name now is)
    and its anonymous volumes are kept out of the ordinary removal path, also one whose unit was refused (the
    two snapshots differed); only a container with the label and a `k3d-` name is ever removed by the k3d
    path. `last_k3d_kept{reason=...}` counts the units a tick found and did not remove
    (`in_use`, `snapshot_mismatch`, `deadline`, `too_large`, or a final-check reason such as `foreign_endpoint`,
    `too_young`): a stale `ep-<id>` endpoint on a cluster's network, or a member created and never started,
    keep a unit every tick, and a count that stays above 0 is that leftover.
    Not on a host with a co-located GitHub agent (`gitea_runner_cleanup_peer_services` other than `none`):
    there the ordinary candidate rules drop every container without a compose `working_dir` or a workdir
    bind mount before the k3d selection runs, and k3d containers have neither, so k3d cleanup does nothing
    there. No host has such an agent today (retired 2026-10-12).
    The limit above applies: a job using an earlier job's cluster only over the network is not seen
    (relay names its clusters and registries per run and recreates them on a clash). Set the var to false
    to put k3d back under the mode; `gitea_runner_reap_mode: off` stops this too.
    NB a leftover container cannot make a runner look busy: the cleanup's busy gate reads act_runner's
    MainPID children only. What starves its idle-only prunes is a queue whose gaps between jobs are all
    shorter than the idle confirmation (3 reads 1 s apart), leftover or not (ailab#2301).
  - It refuses outright (`gitea_runner_reap_refused 1`, logged once per reason) if `capacity` is not 1, or
    the unit's MainPID is missing or not `act_runner`, or the job timeout does not parse or is 0 or over 7
    days (a zero timeout would leave a floor of the 10-min grace alone).
  - A tick whose wall clock stepped more than 2 s against the monotonic clock, between taking the boundary
    and a removal, removes nothing and signals nothing (`wall clock stepped …` in the journal,
    `docker_skipped 1`): docker's timestamps are wall-clock, so a backward step makes new objects look old.
  - Kept, always: the `buildx`/`buildkit` builders, anything matching `gitea_runner_cleanup_infra_exclude_re`
    (ci-runner-1's dsh pin), and anything carrying a label key `ci.keep` or `io.dsh.conductor.image-pin`.
  - On hosts with a co-located GitHub agent, only containers whose compose `working_dir` or a bind mount
    is under the Gitea workdir, and only volumes and networks of those containers' compose projects
    (anonymous volumes there cannot be attributed and are never touched).
  - Read it: `journalctl -t gitea-runner-reap` (`would-reap …` / `reap …` / `ADOPTED …`) and
    `gitea_runner_reap.prom` (`boundary_age_seconds` is -1 until a task line parses; the `last_*` counts are
    from the last pass, stamped by `last_pass_seconds`; `adopted_48h`). The adoption probe counts a
    would-reap object as used when a newer container of the same compose project AND service appears, a
    newer container joins its network or mounts its volume, it is restarted, or (a process) it burns 2s of
    CPU or starts a child after it was first reported.
  - **Switching to enforce** (`gitea_runner_reap_mode: enforce`) is its own reviewed change. It needs two or
    more CI days of log data on every runner showing `adopted_48h == 0`, `boundary_age_seconds >= 0`, and
    no would-reap object that lines up with a failed job.
  - Kill switch: `gitea_runner_reap_mode: off` (role default or host_var). For an immediate stop also set
    `GITEA_REAP_MODE=off` in `/etc/gitea-runner-reclaim.env` (read on the next tick; the next role run
    re-renders that file from the var). The beacon then reports `gitea_runner_reap_mode 0`.
- **Shared-cache integrity check** (`gitea-runner-cache-verify.py`, nightly `gitea-runner-cache-verify.timer`
  at 04:30 + up to 2h random, `Persistent=true` so a host that was off catches up at boot). Every job shares
  `~/.npm/_cacache` and `~/.cache/uv`. A corrupt uv archive fails every later job that installs it (uv
  hardlinks it as-is): a corrupt `cryptography-50.0.2` `.so` on cloud-ci-5 segfaulted every kartra-ai job
  that installed it (2026-10-12). npm checks integrity on read and re-fetches, so a bad npm entry costs a
  download, but it still points at the host.
  - `verify` (as `runner`, throttled) hashes npm content against the digest its path encodes and uv archives
    against their `RECORD`, and queues bad entries in `/var/lib/gitea-runner-cache/purge.queue`. For uv it
    records whether the file changed after unpack (`corrupt_inplace_evidence`: a job wrote through a
    hardlink) and which venvs share the inode. A mismatch is re-read up to twice with O_DIRECT (no page
    cache, a fresh buffer); if a re-read hashes right, the file is intact and the READ was corrupted: a
    `read_flaps` count with the number of bad reads, never queued (see "A runner that corrupts memory"
    below). A re-read that cannot be done (the file vanished) is inconclusive, never corrupt.
  - `apply` (root) purges the queue only as act_runner's ExecStartPre (systemd starts the daemon only after
    it exits, so no Gitea job runs during the purge; the reclaim timer never purges), and
    not when a co-located GitHub job is running at its start (checked once). The cleanup never purges
    itself: in a confirmed idle gap it restarts act_runner (at most every 6h) so the ExecStartPre does.
    Root only validates the queue (runner-owned regular file, strict lines, fixed roots); the purge and
    the uv pointer scan run as `runner`, archives first. Cached uv environments (uvx / `uv run --with`)
    that share a corrupt inode are purged too. A queue not owned by `runner` is ignored and logged.
    To purge now: `systemctl restart gitea-act-runner` (drains the running job first).
  - Beacon `gitea_runner_cache_verify.prom`: `checked`, `corrupt_found`, `corrupt_pending`,
    `corrupt_inplace_evidence`, `read_flaps` (by `cache`), `verify_last_run_seconds`, `verify_duration_seconds`. Read
    `/var/lib/gitea-runner-cache/result.json`, `journalctl -u gitea-runner-cache-verify` (the nightly run)
    and `journalctl -t gitea-runner-cache-purge` (the purges). A fresh install (or any timer change)
    runs one verify at once, so the first beacon does not wait for 04:30. Kill switch:
    `gitea_runner_cache_verify_enabled: false` stops it and drops the queue and the beacon.
  - Alerts: `CIRunnerCacheCorruptPending` / `CloudCIRunnerCacheCorruptPending` (queued 30m),
    `…CacheVerifyStale` (>3d, after 4h of uptime), `…CacheVerifyBeaconMissing` (never ran: 30h on the 24/7
    pool, 6h after 4h of uptime on cloud), `…RootFilesystemFailed` (critical: the textfile collector reads
    NO file, the fast signal of a shut-down root, see section 9) and `…TextfileBeaconUnreadable` (warning:
    one malformed beacon, the others still parse). If the critical fires but SSH works, it is not a
    dead root; two other states read the same: the ONLY .prom on the host is malformed, or the textfile
    directory `/var/lib/prometheus/node-exporter` is missing (removed by hand, or node_exporter started
    before the role created it). Check `journalctl -u prometheus-node-exporter` for which one.
    `corrupt_found` alone pages nobody; corruption on a runner points at its host.
    `…CacheReadFlaps` (warning): see the next item.
- **A runner that corrupts memory** (`…CacheReadFlaps`, or random segfaults across unrelated programs):
  an intact file reads back different bytes. Found 2026-10-12 on cloud3's guests:
  - cloud-ci-7 read an intact `_greenlet...so` BAD/ok/BAD/ok (mtime, ctime and nlink unchanged, the
    per-byte majority matching RECORD). Each bad read had exactly one 4 KiB page wrong, at the same 16
    single-byte offsets.
  - Every cloud3 runner logged segfaults in python/libc/libcrypto/rustc/postgres (cloud-ci-3: 59 in
    8.8 h), while the cloud1/2 runners had none in ~200 h. All cloud3 guests were ballooned (cloud3 at
    199 of 251 GB); none of the cloud1/2 guests were.
  - Count a runner's crashes: `sudo dmesg | grep -c " segfault at "`. Confirm a flap by hashing the file
    a few times past the page cache: `sudo dd if=<file> iflag=direct bs=1M status=none | sha256sum`.
    Dropping the cache (`posix_fadvise(DONTNEED)`, `drop_caches`) is NOT enough while a job keeps the
    file mapped (uv `.so` files hardlinked into live venvs): every re-read hits the same bad page.
    A paused runner can test its own RAM: `memtester <size>` found the bad page on cloud-ci-7.
  - Pause the runner in Gitea (`PATCH /api/v1/orgs/cchifor/actions/runners/<id> {"disabled": true}`,
    org-owner token), then investigate its host. The cleanup never starts a stopped act_runner for a
    purge, so a quarantine sticks.
- **The GitHub agents are RETIRED (2026-10-12).** `github_runner_agent_enabled: false`
  (group_vars/github_runners.yml), and `tasks/retire.yml` removed the unit, scripts, App key and
  `~/actions-runner` from ci-runner-1..6/9/10.
  - Why: ADR 0017 disabled Actions on the GitHub mirror, so they never got a job, while the App key
    (Administration: read/write) sat in a runner-owned file every Gitea CI job could read.
  - The key was revoked on GitHub.
  - The `~/.docker` self-heal and `runner_docker_config_root_owned` moved to `gitea-runner-reclaim.sh`.
  - `gitea_runner_cleanup_peer_services` is `none`.
  - To bring an agent back: mint a NEW App key into SOPS, flip the flag, `just runners`.
  - The paragraph below is history.
- **GitHub agent reclaim on Gitea hosts (historical):** the dormant GitHub agent's `runner-reclaim.sh` runs at every
  agent (re)start and used to `docker rm -f` every container and prune volumes, images and buildx builders,
  with no idea whether a Gitea job was mid-flight. From ailab#1284 (once `/usr/local/bin/runner-reclaim.sh`
  is updated on the host) it skips its whole docker block whenever `gitea-act-runner.service` is enabled
  OR active on the host (`github_runner_reclaim_gitea_unit`), and logs `skip docker reclaim` under tag
  `runner-reclaim`. The rest still runs: journal vacuum, old `_diag` logs, the `~/.docker` ownership repair
  and its beacon (without `runner_docker_build_cache_bytes`, which needs the docker block).
- **Beacons → node_exporter textfile** (`gitea_runner_{reclaim,cleanup}_*.prom`, mode **0644** so
  node_exporter can read them): `gitea_runner_cleanup_{disk_used_percent,disk_freed_percent,build_cache_bytes,
  images_bytes,reaped_containers,busy_skip,last_run_seconds,idle_sweeps_total,idle_sweep_freed_percent}`.
  `idle_sweeps_total` counts filtered idle image prune attempts separately from `held_sweeps_total`.
  `idle_sweep_freed_percent` reports the drop in disk use during the last idle image prune in percentage
  points (`idle_sweep_freed` in state). A flat, rising or unreadable final reading counts as zero.
  Alerts (`monitoring/ci-runners-rules.yaml`):
  **CIRunnerDiskFilling** / **DiskWillFillSoon** (node_filesystem), **CIRunnerCleanupStale** (timer not run
  >1h), **CIRunnerMaintenanceBeaconMissing** (gitea reclaim beacon absent). These migrated off the retiring
  GitHub agent's `runner_reclaim_*` beacons. **CIRunnerBuildCacheHigh was removed on 2026-10-11**:
  `build_cache_bytes` is `docker system df`'s Build Cache SIZE, which under the containerd image store
  includes snapshots shared with images, so it sat above any useful threshold while BuildKit's GC held the
  private cache under its 10GiB cap. Check the cache with `docker buildx du` (Private vs Total); the rules
  file has the measurements. `gitea_runner_buildx_leak.prom` (`gitea_runner_buildx_leaked_{bytes,builders}`)
  feeds **CIRunnerLeakedBuildxBuilders** (Troubleshooting, "Leaked buildx builders").
- **Dangling BuildKit record heal** (section 0 of `gitea-runner-cleanup.sh`): when the docker journal has a
  `failed to commit <X> to <Y> during finalize: … snapshot <X> does not exist: not found` failure AND
  `docker builder du --verbose` still lists record `<Y>`, the next tick waits for a job gap, records the
  attempt, stops `gitea-act-runner` and checks it is stopped, runs `image prune -af` → `systemctl restart
  docker` → `builder prune -af`, and starts the runner again. At most one attempt per 6h; a record still
  listed after a full heal is never retried automatically. A read failure is "unknown": no heal, and the
  beacon keeps its last value. Recovery: the attempt persists `runner_held=1` in
  `/var/lib/gitea-runner-cleanup/buildkit-heal.state` before the stop, and every tick (plus the unit's
  `ExecStopPost=… --recover-runner`) starts the runner until it is seen active. Beacon
  `gitea_runner_buildkit_heal.prom` (`dangling_record`, `runner_held`, `heal_last_seconds`, `heals_total`);
  alerts **CIRunnerBuildkitDanglingRecord** (1h) and **CIRunnerBuildkitHealRunnerHeld** (30m). Manual
  recipe in Troubleshooting below.
- **Thin-pool trim** (`gitea-runner-fstrim-chunked.sh`, nightly `gitea-runner-fstrim.timer`; #1858,
  2026-11-18). On-prem pool only: `gitea_runner_root_nodiscard` and `gitea_runner_fstrim_enabled` are on in
  `group_vars/gitea_runners.yml`; the cloud runners keep the role defaults (off).
  - **Why.** Each runner's root is a 250 GB thin LV on its node's local-lvm (64 KiB chunks, discard passed
    down to the QLC NVMe that etcd shares). The cloud image mounts `/` with online `discard`. Deleting many
    small files sends discards too small and scattered to free whole chunks, so the thin LV does not
    shrink, and under `discard` ext4 never clears a group's "trimmed" flag on a free, so `fstrim` trims
    0 B. Measured 2026-11-18: the cleanup freed ~50 GB inside ci-runner-1 and its thin LV shrank by 1.2 GB.
    The stock weekly `fstrim.timer` would trim all of `/` in one ~80-min burst (TRIM costs ~19 s/GB here).
  - **What the role does.** Drops `discard` from the `LABEL=cloudimg-rootfs` fstab entry (every other
    option kept; `/etc/fstab` backed up) and remounts `/` `nodiscard` live. Stops and **masks**
    `fstrim.timer`. Installs a timer that starts the script at the host's window start (UTC,
    `Persistent=false`). The script trims 2 GiB slices (whole ext4 block groups, constant `-m 64K`) over
    the whole fs from `tune2fs` geometry, at most 96 GiB per run with 20 s between slices, and saves its
    byte offset after each slice so the next night resumes there. Before every slice it checks the stop
    file, the window, the day gate, and the job gate (the cleanup's signal: children of act_runner's
    MainPID, idle confirmed over 3 reads). It waits for a running job and gives up for the night after
    30 min.
  - **Windows** (`host_vars/ci-runner-N.yml`, UTC). A window's tail, how far trimming can run past its
    end, is the kill allowance plus the stuck grace (below) plus one block group, rounded up to minutes (2
    min at the defaults). A `stuck` fstrim can outlast any tail; see "Residual risk".
    Every window plus its tail ends by 05:30, and windows on one node are at least a tail apart: they end
    by 05:25 and sit 5 min apart. The role default, 00:00-05:25 every day, is for a runner without one.
    - ai-node1: ci-runner-1 00:00-01:25, ci-runner-4 01:30-03:10.
    - ai-node2: ci-runner-2 00:00-01:45, ci-runner-5 01:50-03:35 (ci-runner-10, 03:40-05:25, retired
      2026-12-27).
    - ai-node3: ci-runner-3 00:00-01:45, ci-runner-6 01:50-03:35, ci-runner-9 04:15-05:25 **except
      Sundays** (on ai-node3 since 2026-11-26; it kept its ai-node1 window).
  - **Days, and the registry trim on ai-node1.** (History: that unit went with CT 5004 on 2026-11-22; the registry
    is CT 5005 on ai-node3, trimmed by that host's nightly sweep. ci-runner-9 still skips Sundays; the text below
    explains `gitea_runner_fstrim_days`.) The node's weekly registry LXC trim
    ([registry-cache.md](registry-cache.md), "Thin-volume trim") starts Sunday 03:30 plus up to 15 min
    (`RandomizedDelaySec`), then waits out IO pressure per chunk, so it can run for hours; its unit's
    `TimeoutStartSec` ends it by 23:36 Sunday, clear of Monday's 00:00 window. No time window can avoid
    a span like that, so `gitea_runner_fstrim_days` (weekday numbers 1-7 = Mon-Sun, or `mon`..`sun`; default
    every day) is checked at run time before every slice, by the weekday the window **started** (a window
    that wraps midnight belongs to the night it began). ci-runner-9 lists Mon-Sat. ci-runner-1 and -4 end,
    tail included, by 03:15, before the registry trim can start, so they run every day.
  - **The schedule is tested.** `tests/test-fstrim-chunked.sh` reads each runner's node from
    `kubernetes/infra/runners/variables.tf` and the registry timer from registry-cache.md. It fails if a
    window's tail (derived from its kill allowance and stuck grace) runs past 05:30, two windows on a node overlap (tails
    included), the cap does not fit a window (23 s per GiB plus pauses), the rendered unit's
    `TimeoutStartSec` does not cover the window, the registry unit has no deadline or too short a stop time for its
    in-flight chunk, or a window on the registry's node overlaps the registry trim's span (15 min before
    its earliest start to 15 min after its deadline-bound latest end, Sunday into Monday included).
    Moving the registry timer or its deadline means moving the node1 windows or days too.
  - **Each slice** is cut to the budget left (in whole groups), so a run never covers more than the cap,
    and the stop file, the window and the day are checked again right before each FITRIM. It is also
    sized to END in the window: it is cut to what fits before the end at `gitea_runner_fstrim_sec_per_gb`
    (30 s per GiB; less than one group ends the run). fstrim runs as a background child; if it is still
    running `gitea_runner_fstrim_kill_allowance_s` (60 s) after the end, it gets SIGKILL, and only a
    confirmed reap (`wait` on that pid) counts as its exit (no `timeout -s KILL`, whose return did not
    prove that). Reaped: reason `deadline`, exit 0. Still alive `gitea_runner_fstrim_stuck_grace_s` (30 s)
    later: reason `stuck`, **exit 8**, and the fstrim is left running; it keeps the lock (fd 9), so later
    runs exit 7 until it ends. Either way the cursor stays at the slice's start.
    `gitea_runner_fstrim_in_flight` (its own file, `gitea_runner_fstrim_inflight.prom`) is 1 from just
    before each slice until its fstrim is reaped, so `stuck` leaves it at 1. The unit's `TimeoutStartSec`
    is the window's length plus the allowance and the grace plus 10 min, so even a night of many job
    waits ends with the script's own exit. The cursor is written
    with an fsync of the file and of its directory, so it survives a power cut (a reboot also resets the
    trimmed flags, so a lost cursor would mean re-trimming full slices).
  - **Residual risk: overlap across runner VMs on one node is accepted and detected, not prevented.**
    Completion is not bounded: a discard already submitted to the device cannot be cancelled, and a FITRIM
    in uninterruptible sleep outlives SIGKILL, so a slice can run into the next runner's window on the
    same NVMe (which etcd shares). That shows as `stuck` (exit 8), `gitea_runner_fstrim_in_flight` stuck
    at 1, and the alerts below. A **fail-closed admission interlock becomes MANDATORY before the next
    window** when any of these happens:
    - the `CIRunnerFstrimStuck` alert fires once, on any runner;
    - a same-node gap between trim windows shrinks below 5 minutes;
    - a runner is added to a node.

    The interlock is either a host-side coordinator on the Proxmox node, or a reader gate in this script
    that reads its same-node siblings' `gitea_runner_fstrim_in_flight` (their node_exporter on :9100)
    before each slice. A reader gate must **block when a sibling is unreachable**, unless that sibling is
    fenced (known down): treating an unreachable sibling as "off" is not fail-closed. (Decision record:
    #1858, 2026-11-19.)
  - **Alerts** (`kubernetes/apps/infrastructure/monitoring/ci-runners-rules.yaml`, promtool fixtures in
    `ci-runners-rules.test.yaml`). Each needs the role's `gitea_runner_fstrim_enabled 1` marker
    (`gitea_runner_fstrim_enabled.prom`, written by the role, so a host whose timer never fires still
    alerts; turning the trim off removes it, with the beacons).
    - **CIRunnerFstrimStuck** (critical): reason `stuck`. Triggers the mandatory interlock above.
    - **CIRunnerFstrimFailed** (warning): any nonzero exit code, with its reason.
    - **CIRunnerFstrimInFlight** (warning): in flight for over 2h, longer than any run can take (the
      longest window, 105 min, plus the allowance and the grace).
    - **CIRunnerFstrimStale** (warning): no run for over 26h (the timer fires every night, and every run,
      even a quick exit, rewrites the beacon). Also what a stuck fstrim's later exit-7 runs look like.
    - **CIRunnerFstrimBeaconMissing** (warning): enabled 27h ago, never a beacon.
    - **CIRunnerFstrimDeadlineRepeated** (warning): reason `deadline` three nights in a row (49h).
  - **One reboot per runner, once.** A remount does not clear the trimmed flags `discard` left behind; a
    fresh mount does. Reboot each runner once while idle (the "Restart a daemon" rules below), after the
    role has removed `discard` from fstab. Done 2026-11-18 for ci-runner-1/-2/-4/-5/-9/-10, still with
    `discard` in fstab: that cleared their flags, and only groups trimmed between that reboot and the
    role's remount stay flagged until a later reboot. **ci-runner-3 and ci-runner-6 still need it.** A
    runner whose cleanup frees space but whose `submitted_bytes` stays near 0 night after night needs it.
  - **Check it.**
    - Beacon `gitea_runner_fstrim.prom`: `last_run_seconds`, `submitted_bytes` (what FITRIM reported, i.e.
      submitted to the host; whether the thin pool reclaimed it is not visible from the guest),
      `range_bytes`, `cursor_bytes`, `fs_bytes`, `passes_total`, `exit_code`, `exit_reason{reason=…}`.
    - Reasons: `cap`, `full` (whole fs covered), `window` (closed, or less than one group fits before its
      end), `day` (not a night in its days), `busy`, `stopped`, `deadline` (a slice killed past the end
      and reaped; the drive stalled) (all exit 0); `unsupported` or `lock` (1), `invalid` (2),
      `fstrim_failed` (5), `state` (6, state file not writable or not synced), `stuck` (8), `signal`
      (143/130). Exit 7 (another run, or a stuck fstrim, holds `/run/gitea-runner-fstrim.lock`) writes no
      beacon.
    - `gitea_runner_fstrim_inflight.prom`: `gitea_runner_fstrim_in_flight` 1 while a slice's fstrim is
      unreaped; `pgrep -a fstrim` shows a stuck one.
    - `journalctl -u gitea-runner-fstrim.service`: one `slice off=… trimmed=…` line per slice, then the
      reason. `cat /var/lib/gitea-runner-fstrim/state` holds `cursor=` and `passes=`.
    - `findmnt -no OPTIONS /` has no `discard`; `systemctl is-enabled fstrim.timer` says `masked`.
    - Host side, on the node: `lvs pve | grep vm-<vmid>-` should shrink after a run. For etcd, use the
      checks in [registry-cache.md](registry-cache.md), "Verify a run, including that it did not hurt etcd".
  - **Stop it.** For tonight or until removed: `sudo touch /var/lib/gitea-runner-fstrim/stop` (checked
    before every slice and during job waits; it survives a reboot, so `rm` it to resume). Mid-slice:
    `sudo systemctl stop gitea-runner-fstrim.service` (the slice in flight is redone next run). For good:
    `gitea_runner_fstrim_enabled: false`, then `just gitea-runners`; the role stops and disables the timer.
    `fstrim.timer` stays masked: unmask it by hand only if one weekly burst on the etcd drive is
    acceptable. `gitea_runner_root_nodiscard: false` does not put `discard` back.
  - **Rollout:** `just gitea-runners` (the daily fleet converge does not cover the runners).
- **Manual one-shot:** `ssh ubuntu@<ip> 'sudo systemctl start gitea-runner-cleanup.service'` (idle-guarded;
  a no-op if a job is in flight). Emergency disk relief on an idle runner:
  `sudo docker builder prune -f --filter until=24h; sudo docker image prune -af --filter until=24h`.

**Rollout without Ansible (this control node can't run it — no binary; WSL-over-`/mnt/c` is broken, so the
pool is HAND-installed over SSH, mirroring the role):**
- **Non-disruptive role change** (scripts/timers): install the files + `systemctl daemon-reload` + start the
  **TIMER** only — do NOT restart `gitea-act-runner.service` (that interrupts an in-flight job; an
  `ExecStartPre` edit activates on the next natural restart).
- **Restart a daemon** only when the runner is idle: `mp=$(systemctl show -p MainPID --value
  gitea-act-runner.service); pgrep -P $mp` must be empty (0 children = no job). NB: a persistent
  `buildx_buildkit_builder` container is NOT a job — it blocks a strict `docker ps` gate but not the
  children check.
  > **This idle-only rule relaxes on hosts carrying the DRAIN change (ailab#745), and not before.**
  > Check the host first — `grep -E '^KillMode' /etc/systemd/system/gitea-act-runner.service`:
  > * `KillMode=control-group` (or no `shutdown_timeout` in `config.yaml`) → **unchanged, stay idle-only.**
  >   A stop SIGTERMs every process in the cgroup at once, so the in-flight job dies and Gitea reds the
  >   check with ZERO log lines after ZOMBIE_TASK_TIMEOUT (10m), needing a manual rerun.
  > * `KillMode=mixed` → a stop **drains**: systemd signals only the daemon, act_runner finishes the
  >   in-flight job within `runner.shutdown_timeout` (default 10m), and systemd SIGKILLs anything left at
  >   `TimeoutStopSec` (drain + 1min). `systemctl stop` therefore BLOCKS for up to that long — budget for
  >   it in a maintenance window and do not assume a stop is instant.
  >
  > Draining is still not free: the job occupies a capacity slot for the whole drain, so to take a runner
  > out of the pool PROMPTLY, disable it in Gitea first (`PATCH /api/v1/admin/actions/runners/<id>`
  > `{"disabled": true}`) so it accepts no new work, then wait for the current job before stopping.
  > Gitea's `busy` flag is NOT a reliable drain signal — it was observed flapping to `false` while a job
  > was still executing (2026-09-16); the authoritative check is the `pgrep -P $mp` children test above.
- **Commission a new runner / re-provision** without `just`: fresh org token via
  `POST /api/v1/orgs/cchifor/actions/runners/registration-token` (the SOPS `gitea-runner.sops.yaml` token
  may be an empty placeholder) → download `act_runner` → write `config.yaml` (copy an existing runner's) →
  `sudo -u runner act_runner register --no-interactive --instance https://git.chifor.me --token <T> --name
  ci-runner-N --labels self-hosted-hv:host` → install the reclaim/cleanup + daemon units → start.

## 8. AgentForge v2 image-build CI (HOST-MODE) + PREFLIGHT #2
> **Retired 2026-10-31 (ADR 0041).** AgentForge is gone and `cchifor/agentforge` is archived, so nothing
> below builds any more. One image still matters: OpenBao's init, unseal and provision Jobs run the
> `orchestrator` image, pinned by digest `sha256:ed8c94fa…` (built from agentforge commit `f76c9ce`) and
> mirrored as `registry.chifor.me/infra/openbao-bootstrap:orchestrator-f76c9ce`. Zot's `agentforge/**`
> retention keeps it. Rebuilding it would mean unarchiving the repo first (Gitea allows that); the
> intended path is #1536, moving OpenBao off that image. PREFLIGHT #2 (`just ci-runners-preflight`)
> still checks the host-mode pool. The rest of this section is the historical record.

AgentForge v2's gated activation (`plans/2026-07-13-iac-activation-plan.md`, Stage 0/4) builds+pushes its
container images ON this **host-mode `act_runner` pool** — this is the user's deliberate override of the
ADR 0019 §Phasing **"k8s-native CI runners"** proposal (a KEDA `ScaledJob` on the Kata pool). **Host-mode
is the chosen path** for two reasons: (1) the image builds run **privileged host docker**
(`agentforge/deploy/*.Dockerfile` → `docker build`/`push`), and the Kata/gVisor sandbox pool
**deliberately cannot host privileged DinD** (ADR 0019: DinD must "fail closed onto Kata nodes … never
gVisor"); (2) this pool already exists, is proven, and needs no new operators. A k8s-native runner would
duplicate it and still can't do the one job Stage 0 needs. See ADR 0019 (Update 2026-07-22).

**What runs here.** `cchifor/agentforge` `.gitea/workflows/images.yml` (`runs-on: ${{ vars.RUNNER_LABEL }}`
= `self-hosted-hv`, host-mode plain `docker`) builds+pushes to `registry.chifor.me/agentforge/*`:
`orchestrator` (the `agentforge` CLI image — **also the image the OpenBao init/unseal/provision Jobs, the
broker, and the provisioner controller run** = the activation plan's "bootstrap-class" image), `sandbox`,
and `p1-worker`. (The plan's separate `openbao-bootstrap`/`worker` image *names* were consolidated into
`orchestrator`/`p1-worker` — the Stage-0/Stage-4 build path is present on agentforge `main`, not a gap.)
`ailab: just pin-bootstrap`/`just pin-workloads` then pin the emitted `@sha256:…` digests.

**Gitea org Actions config this needs** (`git.chifor.me/org/cchifor/settings/actions`):
- Variables: `RUNNER_LABEL=self-hosted-hv` (+ `STATIC_RUNNER_LABEL=self-hosted-hv`, see §7.4).
- Secrets: `REGISTRY_USERNAME` / `REGISTRY_PASSWORD` (the `registry.chifor.me` push robot; anonymous pull
  needs neither).

**PREFLIGHT #2 — `just ci-runners-preflight`** (`scripts/check-ci-runners.py`): a **read-only** activation
gate — run it before you rely on the pool for a Stage-0/Stage-4 image build (the sibling of
`just nested-virt-verify` for the Kata pool). Per runner (SSH as `ubuntu`) it asserts: the
`gitea-act-runner.service` is active; the **`runner` service account** can reach Docker; the runner is
registered **host-mode** (`.runner` label `self-hosted-hv:host`) to `git.chifor.me`; egress to
`registry.chifor.me` (anonymous pull path) and `git.chifor.me` is healthy; and `capacity == 1`. Then it
queries the **Gitea org runners API** (`/api/v1/orgs/cchifor/actions/runners`) and asserts **every
`ci-runner-1..5` reports `status=online`** — the authoritative "Gitea sees a schedulable runner" signal a
live daemon + a static `.runner` file cannot prove. Exit 0 = pool fit; exit 1 = any host/API check failed
(fail-closed; an unreachable host FAILS, it is not skipped).
- **`GITEA_TOKEN` prerequisite** (for the API check): a token with scope **`read:admin,read:organization`**
  (BOTH — verified: the endpoint 403s with either alone) from a **site-admin or org-owner** account. Mint
  one non-interactively in the Gitea pod: `gitea admin user generate-access-token -u <admin>
  --scopes read:admin,read:organization --raw`. Export it as `GITEA_TOKEN` (or `AF_GITEA_TOKEN`); the
  script keeps it local (never in argv/SSH/logs) and redacts it from errors. Store it out-of-repo. For a
  quick host-side-only check without a token, pass **`--skip-api`** (logged loudly; pool schedulability is
  then NOT verified). Delete/rotate the token in the Gitea UI when done (token endpoints reject token-auth
  deletes — revoke from the account's PAT list or via the web session).
- **Security — host-mode docker is root-equivalent on the VM.** Only **trusted repos / protected events**
  may target the `self-hosted-hv:host` label; a forked / untrusted pull request must **never** receive host
  execution or the `REGISTRY_*` secrets (Gitea does not expose org secrets to fork PRs by default — keep it
  that way), and workflow logs must never echo credentials.

**IP note (2026-07 renumber).** The live pool is **.14–.18** (`ci-runner-1..5`); older docs said
`.47/.48/.49 + .33/.34`. Those addresses were **vacated by an in-guest renumber and reused by the ADR 0019
agent-nodes** (`kubernetes/infra/agent-nodes`, now live at .47/.48/.49). `infra/runners` IPs are
`lifecycle.ignore_changes=[initialization]` (cloud-init sets them once), so the map is documentation.

## 9. Cloud opportunistic runners (`cloud-ci-N` on the cloudlab cluster — ADR 0032)

Extra act_runners on the **cloudlab** Proxmox cluster (cloud1, cloud2 and cloud3 — 15 since
2026-10-12: cloud-ci-6 rebuilt out of quarantine, plus cloud-ci-14/15 on cloud1), same label and same roles as the pool above, so they take
the same jobs. cloud2 hosts runners only since its BIOS SVM was enabled on 2026-10-04 (Gigabyte TRX40
AORUS MASTER: Tweaker → Advanced CPU Settings → SVM Mode, **default Disabled** — a CMOS clear or
Load Optimized Defaults turns it off again; the cloudlab runbook has the check). The cloud
hosts are **powered off by cloud-power when its Auto OFF is enabled**, or on request, so these runners
can be `offline` in Gitea for hours **by design** (Auto OFF has been disabled since 2026-12-21 and the
owner keeps it so, 2026-12-27: the pool runs 24/7 for now) — nothing registers or deregisters at
runtime: act_runner registration is persistent, Gitea only hands a task to a runner that polls, and a
runner is `offline` one minute after its last poll and back the minute the VM boots (`onboot`,
`Restart=always`).

**Where things live.** VMs: `../cloudlab/kubernetes/infra/ci-runners` (`just ci-runners-plan <name>` saves and shows
one runner's plan, and `just ci-runners-apply <name>` applies only that saved plan, there; vmids 61xx, IPs in `docs/network-plan.md`). Config + registration: **this repo**,
`ansible/cloud-runners.yml` → `just cloud-runners` (`inventory/hosts.yml` group
`cloud_gitea_runners`, `group_vars/cloud_gitea_runners.yml`). The group is deliberately NOT a child
of `github_runners`/`gitea_runners`: `just runners`, `just gitea-runners` and
`scripts/check-ci-runners.py` (which asserts every `DEFAULT_RUNNERS` entry is online) never see
it; `--include-cloud` lists them as info. Monitoring: job `ci-runner-cloud`
(`ci-runners-cloud.yaml`, one Service+Endpoints per cloud host carrying a `cloud_host` label) with
rules **gated on the host being up** (`ci-runners-cloud-rules.yaml`) — the 24/7 rules would page
at every OFF.

**The roles, minus the GitHub agent.** `github_runner` runs for its base toolchain only
(`github_runner_agent_enabled: false` skips `tasks/agent.yml`: no App key, no ephemeral wrapper, no
unit); `gitea_runner` runs unmodified with `gitea_runner_cleanup_peer_services: "none"` (the sentinel
for "no co-located runner" — an empty string falls back to the GitHub unit).

**A role change reaches this pool only through `just cloud-runners`.** `just gitea-runners` converges
the on-prem pool alone, so a change to `roles/gitea_runner` is half deployed until the cloud converge
runs as well (a runner asleep at that converge needs `just cloud-runners -l cloud-ci-N` later). On
2026-12-26, cloud-ci-1..15 still ran the `gitea-runner-cleanup.sh` of 2026-12-14, without the drain
under pressure of 2026-12-21 (Troubleshooting): with back-to-back jobs and no gap, cloud-ci-8 reached
98% and cloud-ci-5 93%, while the on-prem pool drained and swept. To see what a runner runs, compare
`sha256sum /usr/local/bin/gitea-runner-cleanup.sh` on it with
`ansible/roles/gitea_runner/files/gitea-runner-cleanup.sh` at main.

**The Homepage OFF button drains at the forge first (ADR 0032 amendment 2026-09-28).** Confirming
OFF on home.chifor.me pauses every enabled `cloud-ci-*` runner in Gitea (`disabled: true` — it
finishes its current job and gets no new one), waits until no cloud runner has a job in flight, and
only then shuts the hosts down; each paused runner is re-enabled once the hosts have been dark for
5 min and Gitea shows it offline. The dashboard shows the phase: `OFF scheduled — waiting for N CI job(s)` with a
**CANCEL OFF** button, `powering off`, or `OFF STALLED` (drain > 4 h 45 min, the job timeout + 15 min, a host still up 40 min
after the shutdown, no node sent it, or the controller restarted mid-dispatch — hosts stay ON,
runners stay PAUSED until CANCEL; after a mid-dispatch restart CANCEL unlocks 40 min after the
shutdown began, because a host may still be going down).
State: `kubectl --context admin@ai -n cloud-power get cm cloud-power-state -o yaml` (runtime object,
not in git); decisions: `kubectl --context admin@ai -n cloud-power logs deploy/cloud-power`.
- **Quarantining a runner during a schedule:** do it after CANCEL or after the schedule finishes —
  the drain re-pauses and later re-enables every cloud runner it owns. A runner already disabled
  when OFF is confirmed is left alone (never re-enabled).
- **Rolling cloud-power back to a pre-2026-09-28 image:** first make sure the page shows no
  schedule (CANCEL it); the old code ignores `cloud-power-state`. If the state was lost with runners
  paused, re-enable them by hand: `PATCH /api/v1/orgs/cchifor/actions/runners/<id> {"disabled":
  false}` for each `cloud-ci-*` that is not deliberately quarantined.
- **Its Gitea PAT** (`chifor` / `cloud-power-drain`, `write:organization`) is in
  `kubernetes/apps/apps/cloud-power/secret-gitea.sops.yaml` (minting + rotation in its header).

**The other shutdown paths still drain inside the guest, in three layers (all needed).**
1. In-guest (§7): `shutdown_timeout: 10m` + `KillMode=mixed` + `TimeoutStopSec=11min`.
2. Hypervisor: every `cloud-ci-*` VM has `startup: order=3,down=720`, which PVE's `pve-guests` stop
   honours at node shutdown (`stopall` uses the guest's `down` before its own default) — so the
   PVE UI and a plain `poweroff` wait up to 10 min for the drain (a longer job is CANCELLED, as on
   2026-09-24; prefer the OFF button).
3. Script: `cluster-power.sh down` (cloudlab `just power-down`) runs the drain detached on the host
   (same 10-min in-guest cap; moving it onto the forge-level drain is a cloudlab follow-up).

**The residual — hard power loss, VM crash, a job longer than the drain window.** Gitea never
re-queues an orphaned task by itself: the zombie reaper fails it after 10 min (`ZOMBIE_TASK_TIMEOUT`,
global — do NOT lower it, a >2 min infra-pg stall would reap every live job). The
`ci-rerun-watchdog` (`kubernetes/apps/apps/ci-rerun-watchdog/`, deployed 2026-09-23, ailab#839) re-runs
a run's failed jobs once when the failure is correlated with the loss of the cloud runner it ran on
(its own observation of the runner going offline, within a bounded window) and the run is still the
current head of its open PR / branch; re-queued jobs go to whichever labelled runner is online (while
the cloud pool is powered off, necessarily an ailab one). **It is in SHADOW mode (`DRY_RUN=true`) for its
first week**: it logs `would-rerun …` and counts `ci_rerun_watchdog_reruns_total{mode="dry_run"}`
but POSTs nothing, so until the `DRY_RUN=false` PR lands a lost job still needs a MANUAL rerun:
`POST /api/v1/repos/{o}/{r}/actions/runs/{run}/rerun-failed-jobs` (201; the run id is in the commit
status `target_url`). Kill switch without a PR: `kubectl --context admin@ai -n ci-rerun-watchdog patch
cm ci-rerun-watchdog-state -p '{"data":{"disabled":"true"}}'` (next scan, ≤ 60 s). Read it via
`kubectl -n ci-rerun-watchdog logs deploy/ci-rerun-watchdog` (one line per decision) and the
`ci_rerun_watchdog_*` metrics; `CIRerunWatchdogScanStale` / `…Missing` fire when it stops scanning.

**Reading an `offline` `cloud-ci-*`.** Check whether the host is up first (`up{job="cloud-node"}`
or cloudlab `just power-status`). Host down = a planned OFF (Auto OFF enabled, or on request),
nothing to do. Host up + runner offline = `CloudCIRunnerDownWhileHostUp` territory: `qm status <vmid>`
on the host, then the daemon.
**Quarantining a runner that corrupts jobs.** Symptom: one `cloud-ci-N` fails jobs the rest of the
pool passes, with host-level errors rather than test failures: git `inflate: data stream error
(incorrect data check)`, segfaults (`exit code: 139`) in npm, pip or python, and checkout failing
in seconds. Prove it before acting. Job logs are overwritten by re-runs, so take the task IDs from
the runner's own journal (`journalctl -u gitea-act-runner | grep 'task .* repo is'`) and look up each
task's outcome in `GET /repos/{o}/{r}/actions/tasks`, then compare failure rates across runners.
To quarantine: `sudo systemctl stop gitea-act-runner` on the VM. It stops taking jobs at once and lets
a running job finish for up to 10 minutes (`shutdown_timeout: 10m`, `TimeoutStopSec=11min`, #745);
a longer job is killed, so stop it while the runner is idle if you can;
then set `started = false` on it in cloudlab `runner_nodes`, `just ci-runners-plan <name>` (only `started` and
`on_boot` `true -> false`) and `just ci-runners-apply <name>`, which applies that saved plan (VM off and not booted
with its host; disk and registration kept); and comment its address out of
`ci-runners-cloud.yaml` and its entry out of `inventory/hosts.yml` in one ailab PR, or `CloudCIRunnerDownWhileHostUp`
fires. Undo all three together after a clean memory test of the host. cloud-ci-6 was quarantined
this way on 2026-09-24 (#848).

During C1 (`docs/runbooks/dev-workers.md`, "VLAN move (C1)"): a runner that is not in cloudlab's `lab_vlan_guests`
keeps its Home entry, so its quarantine plan shows only the `started` and `on_boot` lines above and no `vlan_id` line.
A plan with a `vlan_id` line is applied only as that runner's move.

**A runner whose root filesystem has died** (seen on cloud-ci-5 and cloud-ci-7, 2026-10-12).
- **Symptoms:**
  - The VM is `running` and pingable, and node_exporter still answers.
  - SSH resets during key exchange, and anything that runs a program fails with `Input/output error`.
  - QEMU reports the virtual disk healthy, and `node_filesystem_readonly` stays 0.
  - `node_textfile_scrape_error` for that instance goes to **1 within about a minute**. That is the fast signal; the beacon-missing alerts take 30 min.
- **Cause:** an ext4 error (`htree_dirblock_to_tree` on a directory block) shut the filesystem down. The kernel 6.8 shutdown flag is not a read-only remount, so `/proc/mounts` still says `rw`.
- **Confirm without SSH:** `pvesh get /nodes/<host>/qemu/<vmid>/agent/file-read --file /sys/fs/ext4/sda1/errors_count`. `sda1` because these VMs boot from `scsi0` (check with `qm config <vmid>`; a virtio-blk root would be `vda1`). A non-zero count confirms it; `first_error_func` and `first_error_ino` in the same directory name the failing call and inode. This works because the guest agent is still resident.
- **Recover:**
  1. First check it is still dead: another session or operator may already have reset it. Re-read `errors_count`, and check the PVE task log `/var/log/pve/tasks/index`.
  2. Run `qm reset <vmid>`. The boot replays the journal; the on-disk fsck found the directory intact both times.
  3. A host-side `e2fsck -fy` via `losetup -P` on the stopped VM's LV is needed only if the boot drops into emergency mode.
  4. **If the reset hangs in the initramfs, rebuild instead of repairing.** cloud-ci-15 did this after the 2026-10-30 power cuts (#1507): the reset stopped about 2.4 s into boot; `dumpe2fs -h` on a read-only loop device (`losetup -r -P`) showed `Filesystem state: clean with errors`.
     - `qm stop` alone does not keep it down. `onboot: 1` starts it again at the next morning's host power-on, and `CloudCIRunnerDownWhileHostUp` fires again. If the rebuild has to wait, quarantine it (`started = false`, the quarantine paragraph above).
     - Do it with no OFF schedule in flight (`cloud-power-state`, above). The drain pauses every enabled cloud runner, the new registration included.
     - In this order:
       1. `qm stop <vmid>`, and check that `qm status` says `stopped`. The module sets `stop_on_destroy = false`, so destroying a running guest is a graceful shutdown, and a guest hung in the initramfs never answers it.
       2. If the runner is quarantined, restore its `started = true`, inventory entry and Endpoints address (the quarantine paragraph above). With `started = false` the guest-agent hook cannot reach the VM, and the playbook has no host to run on.
       3. Plan from a cloudlab checkout at `main`. The state and `terraform.tfvars` are local (both gitignored) to the cloudlab checkout that holds them. Since 2026-12-27 the state is in the checkout on dev-worker-4 (CLAUDE.md), not the workstation's. A worktree needs `tofu init -backend-config=path=<that checkout>/kubernetes/infra/ci-runners/terraform.tfstate`, `-var-file` on every plan, and a copy of that checkout's `.env`, because the guest-agent hook runs `scripts/node-ssh.py` from the worktree. Remove the copy afterwards.
       4. Run a plain `plan` of that runner first (`-target` on its two addresses, as in step 5). The only drift allowed is `started = false -> true` on the dead VM, because step 1 stopped it. Never apply that plan: it would only start the hung guest again.
       5. Then plan the replacement of that runner only and apply that saved plan. A bare `apply` re-plans without the `-replace`, and the whole module:
          ```bash
          T=<that checkout>/kubernetes/infra/ci-runners
          tofu plan -var-file="$T/terraform.tfvars" -replace='proxmox_virtual_environment_vm.runner["cloud-ci-N"]' \
            -target='proxmox_virtual_environment_vm.runner["cloud-ci-N"]' -target='terraform_data.enable_guest_agent["cloud-ci-N"]' \
            -out=ci-N.tfplan
          # must be "2 to add, 0 to change, 2 to destroy": that VM and terraform_data.enable_guest_agent["cloud-ci-N"]
          tofu apply ci-N.tfplan
          ```
          During C1 the new VM is created where the tree puts it: on `Home` (its entry), or on `Lab` (`vlan_id = 3`, `192.168.3.N/24`) once its name is in `lab_vlan_guests`, and then with that move's follow-ups (`docs/runbooks/dev-workers.md`, "VLAN move (C1)").
     - The new VM has a new MAC and new SSH host keys, and no guest agent until the role installs it. So the first pin is provisional:
       - on the cloud host, `ip neigh show <ip>` must show the new `net0` MAC;
       - `ssh-keyscan` from the host and from the workstation must return the same key;
       - then replace the `<ip>` line in both the Windows and the WSL `known_hosts`.

       Both scans cross the same L2 segment, so they rule out a stale key, not a spoofed host. Once the role has installed the agent, confirm out of band: `qm guest exec <vmid> -- cat /etc/ssh/ssh_host_ed25519_key.pub` must print the pinned key. If it does not, remove the pin, and treat what the play ran against as untrusted.
     - Run `just cloud-runners -l cloud-ci-N` (from WSL, with the up-to-date checkout's `ansible/ansible.cfg` as `ANSIBLE_CONFIG`; see "no hosts matched" under Troubleshooting below). It registers a NEW runner row, and the dead one lingers `offline` under the same name.
     - Delete the old row only when every run it took is terminal and completed longer ago than the watchdog's lookback: `LOOKBACK_SECONDS` in `kubernetes/apps/apps/ci-rerun-watchdog/deployment.yaml`, 7200 s today. The lookback (the "Never delete" paragraph below) is keyed on the run's `completed_at`, not on the runner's `last_online`. Send `DELETE /api/v1/orgs/cchifor/actions/runners/<old id>` with cloud-power's `write:organization` PAT, from inside the `cloud-power` pod so the token never leaves it. Read the ids and their tasks from the Gitea DB (`action_runner`: `name`, `last_online`, `deleted`; `action_task.runner_id`), because the workstation PAT cannot list org runners.
- **While it is down,** the act_runner daemon keeps running from memory and can accept a job and fail it. If a reset is not possible right away, pause the runner in Gitea from outside: `PATCH /api/v1/orgs/cchifor/actions/runners/<id>` with body `{"disabled": true}`.
  - The endpoint is in the deployed Gitea's API (1.26.1, `EditActionRunnerOption`), and the cloud-power drain uses it (`set_disabled` in `kubernetes/apps/apps/cloud-power/app.py`). It needs a token with `write:organization`: cloud-power's PAT, or an org owner. The workstation PAT cannot.
  - A paused runner finishes nothing new and keeps its registration. Never DELETE it here (see the next paragraph).
  - After the reset, send the same PATCH with `{"disabled": false}`, unless the runner was deliberately quarantined.
- **Do not walk a whole filesystem** (`find / -xdev …`) on a cloud3 guest while diagnosing. That walk is what tripped both shutdowns on 2026-10-12. Targeted reads of a few thousand files were fine.

**Never delete a `cloud-ci-*` registration while a job of theirs may be within the watchdog's
2 h lookback** — the API resolves `runner_name`/`runner_id` from the live runner row and the
watchdog fails closed on an unknown runner.

**Rollback.** One runner: `systemctl stop gitea-act-runner` (drains), `tofu destroy -target` in
cloudlab, wait > 2 h, `DELETE /api/v1/orgs/cchifor/actions/runners/<id>` (else it lingers offline,
as `ci-runner-8` did), drop its Endpoints address + IPAM row. The tier: all of the above ×N, remove
`ci-runners-cloud*.yaml`, the inventory group and playbook, release the IPs.

## 10. Light pool (`self-hosted-light` on ci-runner-2)

**What it is for.** More than half of all tasks run for two minutes or less. These are mostly platform's
pull-request micro jobs: path filters, guards and bypass-trailer detection. Together they are 2.9 % of runner
time, yet each waited for a heavy slot behind jobs of an hour. From 48 h of runs (to 2027-01-01 13:16Z):

- The platform jobs that move (below) ran 635 tasks, p50 15 s, p90 54 s, max 247 s.
- They waited for a heavy slot p50 3.2, p90 15.3 and max 52 minutes, 59 job-hours of waiting.
- Replayed on six light slots from the moment each became ready, they wait p50 7 s, p90 20 s, max 63 s.

CI's `changes` is one of them, and every heavy job of a platform pull request waits for it. So its wait
also came off the front of every platform run.

**The cost.** ci-runner-2 leaves the heavy pool: six on-prem heavy slots become five, and about 21 become 20 in
the day. The moved jobs gave back about 0.1 slot of heavy time on average.

### The design: a VM to itself

- The pool has the VM to itself. On ci-runner-2 the heavy act_runner is drained, stopped, disabled and
  masked, and so are docker and containerd; the socket file the stopped docker.socket keeps is deleted. The light role deletes the heavy registration, work trees, caches,
  docker client config, and what trusted jobs left in /tmp, /var/tmp and /dev/shm. No trusted heavy push job
  runs on that kernel any more. The heavy role refuses a host with `gitea_light_runner_enabled: true`, and the
  light role refuses one with `gitea_runner_enabled: true`. The chunked trim timer keeps running: it reads
  "no job" from the masked heavy unit (MainPID 0).
- The conversion runs only from `just gitea-light-runners`, which passes `gitea_light_runner_convert=true`.
  Any other run, a plain `just gitea-runners` too, leaves an unconverted VM as it is. The role refuses while
  the heavy act_runner has a job (a child of its main process) and changes nothing. The heavy unit file lives
  in /etc/systemd/system, where a mask must go, so the role deletes it first and masks after. A marker,
  `/etc/gitea-light/converted`, then lets every later run keep the pool current without the flag.
- There are six slots (`gitea-light-1..6.service` in `gitea-light.slice`). Each runs as its own system user
  `gitea-light-N` (uid and gid 59100+N, pinned), with no other group (no docker, runner, sudo or adm), no
  login and no home on disk.
- **Registration.** Every start registers the slot anew as an **ephemeral** org runner, named
  `ci-runner-2-light-N-<utc stamp>`, with the one label `self-hosted-light:host`. The root
  `ExecStartPre=+gitea-light-prepare` does this. Gitea (v1.26.1) enforces the one job on the server:
  - `PickTask` gives an ephemeral runner nothing while it holds a task.
  - When that task is done, `UpdateTask` deletes the row, and the runner's token is then refused.
  - So the `.runner` a job can read (it shares the daemon's uid) cannot fetch a second job, or declare the
    heavy label to get one.

  The registration token is the org token of `ansible/secrets/gitea-runner.sops.yaml`. It stays on the VM as
  root 0600 in `/etc/gitea-light/registration`. No slot can read it, or see the root process that uses it
  (ProtectProc=invisible).
- **One job per start.** `act_runner daemon --once` polls until it gets one task, runs it and exits. Then
  `KillMode=control-group` kills every process left in the slot's cgroup, and `Restart=always` starts the next
  one.
- **Filesystem.** HOME, the work tree and act's action and tool caches live in a tmpfs (2G) that each start
  creates empty and each stop discards. /tmp (1G), /var/tmp (256M) and /dev/shm (256M) are tmpfs mounts of the
  slot's own, so nothing a job writes reaches the VM's disk, and the slot's 3G MemoryMax caps them all together. The rest of the system is read-only
  (ProtectSystem=strict), /home, /root and /run/user are inaccessible (ProtectHome=yes), and the docker, containerd, system bus and snapd
  paths are inaccessible, along with the heavy instance's state. Also set: no capabilities, NoNewPrivileges,
  RestrictSUIDSGID and RestrictNamespaces. Each slot's config in `/etc/gitea-light` is root 0644, so a job
  cannot change the label its next start declares.
- **Egress.** The nft table `inet gitea_light` is loaded by `gitea-light-nft.service`, and every slot
  `BindsTo=` it. For the slot uids only, it:
  - allows the resolved stub;
  - refuses broadcast and multicast;
  - refuses the VM's own addresses, except loopback ports outside `gitea_light_host_ports` (22, 53, 9100), so
    jobs' own test servers work;
  - refuses every interface but the uplink;
  - refuses the runners' cache port 8088 on every address.

  The LAN and the internet are reachable as from any runner.
- **Fail closed.** Before every start, prepare checks three things:
  - the table is loaded and holds this slot's uid (a table written for a smaller pool does not);
  - `kernel.yama.ptrace_scope` is at least 1 (pinned by the role), so a job cannot read act_runner's memory;
  - no host listener that a slot could reach is on a port outside `gitea_light_host_ports`. A slot reaches the
    VM's own addresses through loopback only, so this counts the listeners on a wildcard or loopback address
    with no interface but lo. Slot units run in `gitea-light.slice`, which systemd places under `gitea.slice`,
    so a job's own server is in `/gitea.slice/gitea-light.slice/` and is skipped.

  If any check fails, the slot does not start. After any failure, of prepare or of the run,
  `gitea-light-release` waits 20 s before the restart, so a broken slot does not register a runner every second.
  A clean end of a job restarts the slot after 1 s.
- **Acceptance at every converge.** Before the slots start, the play runs `gitea-light-probe-N.service` for
  every slot, with the slot's own uid and the same sandbox include. First it checks as root that every target a
  probe must be refused really listens, so a refusal proves the rule. A probe counts only ECONNREFUSED, EPERM or
  EACCES as refused, and a timeout fails. A path hidden with `InaccessiblePaths=` is still visible, so the probe
  tries to open it (list, read or connect) instead of asking whether it exists.
  - It must be refused: node-exporter and ssh on loopback and on the LAN address, another runner's cache
    server, a LAN broadcast, the docker socket, /home/runner, the registration token, the other slots' dirs,
    any write outside the tmpfs, /tmp and /dev/shm, and any other user's process in /proc.
  - It must work: a server of its own on loopback, DNS, TLS to the forge, and the internet.
  - Any surprise fails the play.

**What replaces the heavy reaper.** On a heavy runner the reaper guarantees that nothing a finished job
started is still running when the next job begins. For a slot:

- every job is a new act_runner process, and systemd kills the slot's whole cgroup in between;
- every job gets a new tmpfs;
- every job has a new registration;
- the slots are separate uids with private /tmp, /dev/shm, IPC and mount namespaces.

**What it does not change.**

- Gitea gives EVERY non-fork task all org-level and repo-level secrets, not only the ones its workflow names
  (models/secret/secret.go, `GetSecretsOfTask`). A light task therefore holds them in its act_runner's memory,
  as a task on any runner does. "Needs no secrets" limits what a job's steps use, and the light pool changes
  nothing about who can reach the secrets. A job reads them through its workflow file, as on every runner.
- The slots share the VM's network namespace. Loopback and abstract unix sockets are open between light jobs.
  That is accepted: they are the same class of job, with one exception below.
- The job token is whatever Gitea gives the run.

### What moves

- **platform** (a repo variable `STATIC_RUNNER_LABEL=self-hosted-light` on cchifor/platform). The routing
  expression `github.event_name == 'pull_request' && STATIC || RUNNER` keeps these to pull_request events:
  - the AI attribution guard;
  - in ci.yml: changes, python-coverage-floor, weld-namespace-guard, keycloak-seed-scope-guard,
    url-namespace-guard, runner-reclaim-guard, docs-guard, eval-lane-evidence, keycloak-sync and owner-ack;
  - in contract.yml: detect-bypass-trailer and changes;
  - in e2e.yml: detect-bypass-trailer, scope and smoke.

  None references a secret. owner-ack uses the job token and a user-list variable. None runs docker: their
  first step, a continue-on-error "reclaim workspace" `docker run`, has nothing to clean on a slot.

  First, a platform CI-files-only PR moves the STATIC-routed jobs that do need docker or a secret to
  `RUNNER_LABEL`: platform-guards and e2e-static-checks (testcontainers), contract consumer, coverage-report
  (a Gitea token secret) and merge-reports (S3 secrets).
- **ailab.** relay's `relay-agent-plan-review` (every 15 minutes, on push and on dispatch) runs 8 s of work
  but waited 25-27 minutes. It has no secret and no docker. It uses the job token (contents: write,
  pull-requests: write, on ailab) to post its review status, so it is the one trusted job among PR jobs. It
  opens no listener, which should be confirmed once with `sudo ss -xlp; sudo ss -ltnp` during one of its runs.
  It runs here while the ailab repo variable `PLAN_REVIEW_RUNNER_LABEL` is `self-hosted-light`, and on the
  heavy runners without it. No other job reads that variable. While it is set there is no fallback: with no
  light runner online the job waits. The way back is under "Rollback".
- **Not moving:** platform's orphaned-push-guard (a forge token secret) and eval-evidence trusted-evidence
  (pull_request_target, two secrets). None of ailab's own short jobs moves either: each runs a docker image.

### Apply (owner or operator, from dev-operator, never the workstation)

1. Merge the platform PR that routes its docker and secret jobs to `RUNNER_LABEL` (a no-op today).
2. Drain ci-runner-2. Pause it in Gitea (Org settings, Actions, Runners, or `PATCH
   /api/v1/admin/actions/runners/<id>` with `{"disabled": true}`). Then wait for its job to end:
   `pgrep -P "$(systemctl show -p MainPID --value gitea-act-runner)"` prints nothing.
3. Check that the org registration token in `ansible/secrets/gitea-runner.sops.yaml` is the current one.
   Reading it in the UI ("Create new runner") or with `GET /api/v1/orgs/cchifor/actions/runners/registration-token`
   does not rotate it. Creating a new one does, and then this file must be updated at once. If it is stale,
   put the current one in with `sops` on dev-operator. The owner-op tool has no mode that carries a response
   into SOPS.
4. `just gitea-light-runners -e gitea_light_slots=1`: one slot first. This is the run that converts the VM, and
   it refuses while the heavy act_runner still has a job. Before the conversion it tries the heavy runners'
   cache servers (port 8088) from the host, in sorted address order, and keeps the first that answers, as the
   probe's refused target (so a later converge changes the probe only when that peer stops answering);
   if none answers it stops, with nothing converted (`-e gitea_light_probe_cache_peer=ADDRESS` names one).
   The play fails before any slot starts if a probe or an assert does not hold. Read slot 1 back (below),
   then run `just gitea-light-runners` for the whole pool.
   Afterwards `journalctl -u gitea-light-1 -n 20` shows `registered ci-runner-2-light-1-… (ephemeral, …)`, and
   Gitea lists six `ci-runner-2-light-*` runners online.
5. Dispatch `light-pool-canary` (ailab, Actions, Run workflow) and wait for green. It covers checkout, a node
   action, uv with a downloaded Python, pytest, a loopback server, and no docker.
6. Delete the heavy `ci-runner-2` runner row in Gitea. It is offline, and its token is gone from the VM.
7. Switch: on cchifor/platform set the repo variable `STATIC_RUNNER_LABEL=self-hosted-light` (Settings,
   Actions, Variables). The org variable stays `self-hosted-hv` for every other repo.
8. relay: set the ailab repo variable above, then dispatch `relay-agent-plan-review`. If an older run of it is
   still queued, cancel that one: it keeps its old label, and newer runs wait behind it. See that the new run is
   green on a light runner, and look for a listener during it (above). If it is not green, go back at once:
   step 1 of "Rollback".

**Rollback.** Delete the platform repo variable, and the jobs go back to the org's `self-hosted-hv` at
once. The same for the plan review with step 1 alone, also whenever no light runner is online for longer than a
few of its quarter hours. To give the VM back to the heavy pool, all steps:

1. Delete the ailab repo variable `PLAN_REVIEW_RUNNER_LABEL` and dispatch `relay-agent-plan-review`. Then cancel
   a run of it that is still queued with the light label: no runner would take it any more, and newer runs wait
   behind it.
2. `systemctl disable --now gitea-light-{1..6} gitea-light-nft`, then `rm -rf /etc/gitea-light` (the
   registration token and the conversion marker).
3. `systemctl unmask docker.socket docker.service containerd.service gitea-act-runner`.
4. Take the host out of `gitea_light_runners` and drop the two lines of its host_vars.
5. `just runners && just gitea-runners`. The heavy role writes its unit file again, and its registration is
   created anew, since its `.runner` is gone.

### Operations

- **The other runner recipes on this VM.** It stays in `github_runners` and `gitea_runners`. `just runners`
  still converges the toolchain the light jobs run on (node, uv, k6, the job packages); on a VM with
  `gitea_light_runner_enabled` its github_runner role neither starts nor restarts docker, so docker stays
  masked. The first play of `just gitea-runners` skips the heavy role here and applies lan_direct_dns, whose
  resolver stub binds with IP_FREEBIND and needs no docker0.
- **Orphan rows.** A slot stopped while idle (a converge, a reboot) leaves its registration offline in Gitea,
  with no token on the VM. The alert rules count `<vm>-light-*` rows as the VM, so these rows neither page nor
  count as orphans. The preflight neither gates on them nor warns. Delete them in the UI now and then.
- **A new host service** on a port outside `gitea_light_host_ports` stops the slots at their next start
  (prepare logs which listener). Stop the service, or add its port: slots are then refused that port on
  loopback too.
- **A converge that changes a slot** restarts the slots that were running, before any new slot starts. A
  running job gets 25 s to end and is then cancelled: re-run it.
- **A smaller pool** (a lower `gitea_light_slots`): the converge stops the slots above the new number and
  deletes their units, configs and directories, all before it narrows the egress table. Their users stay,
  with nothing to run.
- **All slots offline** fires `CIRunnerOfflineInGitea` for ci-runner-2 after 15 minutes. Read
  `journalctl -u 'gitea-light-*'`: prepare says why a slot does not start.

## Disk cache mode (`cache=unsafe`, ADR 0042)

The on-prem runner root disks run `cache=unsafe` (`var.runner_disk_cache` in `kubernetes/infra/runners`). So do the two
reviewer VMs, which are out-of-band. QEMU acknowledges the guest's flushes without passing them down, so CI fsyncs stop
being device FLUSHes on the NVMe the node's etcd member uses. The trade-off: a **host** crash can lose a runner's recent
writes. Runner disks are rebuildable, and no power loss is assumed.

**Applying a cache change.** QEMU takes it only on a full stop/start, and `reboot_after_update = false` keeps
`tofu apply` from bouncing every runner at once. Apply it one runner at a time, each from its saved plan (§3), and
during C1 the plan has no `vlan_id` line (one with it is applied only as that runner's move). Then, for
**one runner at a time**:
1. Pause it in Gitea (Disable runner; or the operator's one-shot-token script). Wait until it has no running task.
2. On its host, run `qm shutdown <vmid> --timeout 300 --forceStop 1`, then `qm start <vmid>`. `--forceStop` stops a
   guest that ignores ACPI (a hung docker or a stuck job) after the timeout; without it the VM would stay up on
   the old cache mode. A PVE stop/start applies pending changes; an in-guest reboot does not.
3. Verify that `qm config <vmid> | grep scsi0` shows `cache=unsafe` and that `qm pending <vmid>` has no pending
   `scsi0`. Then check from the guest that `/` is mounted and the runner service is active.
4. Resume it in Gitea.

**Reviewers** (4501 reviewer-1 and 4502 reviewer-2, on ai-node3; not in tofu): rewrite the drive line with the
cache property REPLACED, not appended. The lines already carry `cache=none`, and Proxmox rejects a duplicate key.
On ai-node3, for each `<vmid>`:

```bash
cur=$(qm config <vmid> | sed -n 's/^scsi0: //p')
case "$cur" in
  *cache=*) new=$(printf '%s' "$cur" | sed -E 's/cache=[a-z]+/cache=unsafe/') ;;
  *)        new="$cur,cache=unsafe" ;;
esac
qm set <vmid> --scsi0 "$new"
```

Repeating it is a no-op. Check that `qm pending <vmid>` shows the new `scsi0` with `cache=unsafe`. Then do the same
stop/start while the reviewer has no review running.

**After every `tofu apply` in `kubernetes/infra/runners`:** `reboot_after_update` is false
(`var.runner_reboot_after_update`), so any non-hotpluggable change stays pending. On each host, run
`for v in <the node's runner vmids>; do qm pending $v | grep -q '^new' && echo "$v has pending config"; done`, then
drain and stop/start the runners it lists.

**After a host crash:** a runner whose filesystem shows errors (`dmesg`, `tune2fs -l` "FS Error count") is
**rebuilt** (tofu plus the gitea_runner role), not repaired.

**Rollback:** set `runner_disk_cache = "none"` (and `cache=none` on the reviewers), then the same drained
stop/start for each.

## Day-2
- **Runner version bump:** set `github_runner_version` (role defaults) → `just runners` (re-extracts;
  the agent also auto-updates on connect).
- **App key rotation:** generate a new key on the App, re-encrypt `github-runner.sops.yaml`, `just
  runners`. Revoke the old key.
- **Rebuild a VM (DR):** that runner's saved plan and its apply (§3; it recreates the VM) → `just runners`.
  Stateless/ephemeral — no data loss. During C1 a runner in `lab_vlan_guests` is recreated on `Lab`, and any other on
  `Home` (`docs/runbooks/dev-workers.md`, "VLAN move (C1)").
  ci-runner-1's dsh validator image pin is removed in C1 (dsh is retired; `dsh.md` § "The conductor
  validator image pin on ci-runner-1" has the play and its check), so ci-runner-1 rebuilds like the others.
- **Teardown:** `tofu -chdir=kubernetes/infra/runners destroy`, then remove the offline runners in the
  GitHub UI.

## Troubleshooting
- **Drain under pressure** (`CIRunnerDrainStuck`, `CIRunnerHeldSweepNoProgress`, `CIRunnerPoolDraining`;
  2026-12-21).
  - **Why it exists.** With capacity 1 and a saturated queue, act_runner fetches the next task the moment
    its slot frees: `fetch_interval` spaces only empty fetches. So the cleanup's wait for a gap between
    jobs never succeeds. On 2026-12-21, ci-runner-3, -6 and -9 sat between 75% and 92% for hours with no
    unwindowed prune. Their "gap" sweeps freed 0 points because a new job had started before 3b and 3c ran.
  - **What it does.** The cleanup drains a runner in two cases: at or over
    `gitea_runner_cleanup_hold_pct` (80%) with no gap, or after a gap sweep that skipped its unwindowed
    prunes as busy and still ends at or over that threshold. A drain does three things:
    1. It persists `drain_pending` and runs `systemctl stop --no-block gitea-act-runner`. act_runner takes
       no new job and lets the running one finish. `KillMode=mixed`, and `shutdown_timeout` is 275 min,
       above the 4h30m job timeout.
       While the drain is pending, nothing is pruned beside that job, not even at 92%. A prune's
       containerd GC can kill the job, and the held sweep follows it.
    2. When the unit is stopped, the cleanup sweeps it held. If the disk is still at or over the
       threshold, that sweep is a full builder prune and a full image prune, whatever the cap and
       `full_prune_pct` say. The runner unit's `ExecStopPost` (`--drain-done`) starts this sweep as soon as
       the last job ends.
    3. It starts the runner and clears the drain once it sees the runner active. It does not release the
       runner when:
       - the disk is still at or over 92% after the sweep;
       - the disk cannot be read, before or after the sweep;
       - the co-located runner's job made it skip the full prunes;
       - the sweep skipped the full prunes because the disk was under 80%, but it is at or over 80% again
         by the end.

       In each of these cases, the next tick sweeps again. A failed start is retried by later ticks, each
       of which reads the disk first. At 92% or more, or with an unreadable disk, the runner is swept
       held again instead of started.
    - Until the unit reads `inactive` or `failed`, a tick prunes nothing, even when the job detector
      reads idle or a gap appears.
    - If a stop by the heal, Cargo target sweep or idle image sweep catches a job, the unit can still
      be `deactivating` when the stop returns. The cleanup hands the wait to the drain, clears
      `runner_held` and queues no start behind the stop. The drain sweeps and starts the runner
      once the job ends.

    At most one drain runs per `gitea_runner_cleanup_hold_cooldown_sec` (1 h).
  - **Its state.** Read `drain_pending=`, `drain_since=`, `drain_restart=` (the runner was released and its
    start is outstanding), `drain_last=` and `held_sweeps_total=` in
    `/var/lib/gitea-runner-cleanup/buildkit-heal.state`. The beacon fields are
    `gitea_runner_cleanup_drain_pending`, `drain_since_seconds` (a Unix timestamp, 0 when no drain is
    pending), `held_sweeps_total`, `held_sweep_freed_percent` and `destructive_skipped_busy`. The cleanup
    keeps ticking while a runner drains, because its unit is deliberately not ordered after the runner's. To see why it drained or held:
    `journalctl -t gitea-runner-cleanup | grep drain:`.
  - **`CIRunnerDrainStuck`.** If `systemctl is-active gitea-act-runner` says `deactivating`, a job is still
    draining: let it finish, or `sudo systemctl kill gitea-act-runner` to give up on it. If it says
    `inactive`, the held sweeps cannot get the disk under 92%: find what fills it
    (`sudo du -xh -d2 / | sort -h | tail`), free it, and the next tick starts the runner. Starting the
    runner by hand also ends the drain: the next tick sees it active and drops `drain_pending`.
  - **`CIRunnerHeldSweepNoProgress`.** The bytes are outside docker's image store and build cache. Check
    the BuildKit `cache.db` (below), Cargo target directories under `/home/runner/.cache`, and leaked
    buildx volumes.
  - **`CIRunnerPoolDraining`.** Half or more of the pool is draining at once. Drains are per runner and are
    not coordinated. Each runner finishes its job first, so the pool only shrinks; but if the queue cannot
    wait, start a drained runner by hand (`sudo systemctl start gitea-act-runner`). Its next tick drops the
    drain and arms the 1 h cooldown.
  - **Cost.** Every stop now waits for the running job: a restart and a converge both do. The converge's
    restart handler is `no_block`, so the play does not wait. A VM shutdown waits only until the
    hypervisor's own shutdown timeout, which then kills the job as before.
- **BuildKit cache.db** (`CIRunnerBuildkitDbLarge`, or a disk the image prunes cannot move).
  - **What it is.** `/var/lib/docker/buildkit/cache.db` is BuildKit's solver cache-key index, a bbolt file
    with four buckets: `_links`, `_backlinks`, `_result` and `_byresult`.
  - **What it is not.** It does not hold the cache records. Those, and the containerd leases that keep
    their snapshots, belong to BuildKit's cache manager, and `docker builder du` and the prunes work on
    them.
  - **Why it grows.** The index keeps growing, never gives space back, and `docker system df` does not
    count it. On 2026-11-08 it was 24.6 GB on ci-runner-2 (.15), against 0.2-2.5 GB on the other runners.
  - **Reset it in a drained window.** BuildKit creates an empty one at start. Without the index the old
    records can no longer be matched, so the next builds are cold, but nothing is orphaned: the records
    are still pruned as usual.
  - **Don't compact it.** `bbolt compact` copies every link: on .15 it had written 7.6 GB after 22 minutes,
    with docker down.

  1. Wait for an idle gap. Then stop the runner with `sudo systemctl stop gitea-act-runner` (it drains), and
     stop `gitea-runner-cleanup.timer` too. Wait for a running cleanup to end.
  2. `sudo docker builder prune -af`. The build cache is cold after the reset anyway.
  3. `sudo systemctl stop docker.socket docker.service`, then
     `sudo mv /var/lib/docker/buildkit/cache.db /var/lib/docker/buildkit/cache.db.old`.
  4. Start docker and check that BuildKit works:
     - `docker info` and `docker builder du` answer;
     - a two-line build (`FROM scratch` + `COPY x /x`) run twice reports `CACHED` the second time.
  5. Delete `cache.db.old`, then start the timer and the runner.

  If a check fails: stop docker, move the old file back, and start it again. On .15 the reset took 8 s,
  and the new file was 64 KB.
- **Leaked buildx builders** (`CIRunnerLeakedBuildxBuilders` / `CloudCIRunnerLeakedBuildxBuilders`:
  `gitea_runner_buildx_leaked_bytes` over 10 GB for 1h).
  - **What they are.** `docker/setup-buildx-action` (and `docker buildx create`) gives a job a
    docker-container builder: a container `buildx_buildkit_<name>` running buildkitd, and a volume
    `buildx_buildkit_<name>_state` that holds that builder's whole build cache. The action removes both
    in its post step, so a cancelled or killed job leaves them behind.
  - **Why they matter.** Nothing reclaims them. The cleanup's container reap skips every builder, and
    its per-builder `buildx prune` runs as root, which lists none of the jobs' builders: those are
    registered under `/home/runner/.docker/buildx` (`sudo -u runner docker buildx ls`). On 2026-11-17
    they held 20.1 GB on ci-runner-9, 20.5 GB on ci-runner-10 and 5.7 GB on ci-runner-6, and
    ci-runner-5 had two running for 14h. That space pushed the runners into full cache wipes.
  - **The metric.** The cleanup counts as leaked a `buildx_buildkit_*_state` volume no container uses,
    or a `buildx_buildkit_*` container whose own state volume BuildKit has not written for 12h.
    - Inactivity, not age: a builder that later jobs reuse by name (`rmv-builder` on ci-runner-9) can be
      weeks old and busy.
    - "Written" means the newest mtime of BuildKit's `*.db` files in the volume's first three levels. That
      is cheap and bounded, with no walk of the snapshots.
    - A builder with no such database (none yet, or a layout the search does not know) has unknown
      activity, and is not counted. A directory's own mtime is not evidence.
    - It writes `gitea_runner_buildx_leaked_bytes` and `gitea_runner_buildx_leaked_builders` every tick,
      to `gitea_runner_buildx_leak.prom`.
    - Sizes come from `du`, which walks the volume. So each leaked volume's size is cached in
      `/var/lib/gitea-runner-cleanup/buildx-size.cache` for 1h, and re-walked sooner only when its
      activity changes. The bytes can therefore lag a growing volume by up to an hour.
    - A docker, `find` or `du` call that fails or times out writes nothing, so the last value stays.
  - **Why it does not reap them itself.** Removing a builder kills its buildkitd. Nothing can stop a
    build from attaching between a check and the removal: a stop of the runner gives a job only the
    10-minute drain, and nothing stops another start. Two review rounds on ailab #1832 ended in that
    owner decision.
  - **Reap them by hand**, with `scripts/ci-runner-buildx-reap.sh` (used on ci-runner-5/-6/-9/-10 on
    2026-11-17, 64 GB freed; hardened after review). The script:
    - refuses unless `gitea-act-runner` has no child processes across 3 reads, 1 s apart. A probe that
      fails counts as busy: only `pgrep` exit 1 means idle;
    - removes builder containers 6h or older, then every builder state volume no container uses;
    - only touches the exact names the metric uses (`buildx_buildkit_<name>`,
      `buildx_buildkit_<name>_state`);
    - skips, and never removes, anything it cannot read: a failed `docker inspect`, an empty or
      unparseable creation time, unreadable volume users, or a volume `du` cannot size;
    - re-reads the idle check before each removal.

    1. List first (read-only): `ssh ubuntu@<ip> 'sudo bash -s list' < scripts/ci-runner-buildx-reap.sh`.
       It prints each builder container's age and state, and each builder volume's size and users.
    2. If the list is what the alert said, and the runner reads idle, remove:
       `ssh ubuntu@<ip> 'sudo bash -s remove' < scripts/ci-runner-buildx-reap.sh`. It exits 3 and stops
       as soon as a job shows up. Run it again in the next idle gap.
    3. Check that the metric drops on the next cleanup tick (15 min), and `df -h /`.
  - **Its limits, plainly.**
    - It is operator-run, one runner at a time, and only on an idle runner.
    - Idle means "act_runner has no child process". That reads false between a job's steps, and it cannot
      see a docker-executor job or a detached compose stack. A builder a job reuses by name could
      still be in use: look at the list first.
    - A 6h-old builder container goes whatever it is doing, and a volume goes once no container uses it,
      at any age.
    - The docker calls have no timeouts. A wedged daemon hangs the script, not the runner.
    - The next build on a reaped builder is cold.
- **Every docker build on ONE runner fails at finalize with `failed to commit <id> to <id2> during
  finalize: failed to stat active key during commit: snapshot <id> does not exist: not found`, whatever
  the PR** (same job passes on a rerun that lands elsewhere): a build lost its client while BuildKit was
  committing a layer (a cancelled run, or `session healthcheck failed fatally` in the docker journal) and
  left a cache record pointing at a missing snapshot. Seen on ci-runner-3 (09-28), ci-runner-9 (10-04,
  33 failed builds in 14h) and ci-runner-1 (10-07). The cleanup timer heals it on its own (section 7,
  "Dangling BuildKit record heal"); **CIRunnerBuildkitDanglingRecord** means it could not.
  - *Find the runner:* the job log names it; or grep every runner:
    `sudo journalctl -u docker.service --since -1d | grep -c 'during finalize.*snapshot .* does not exist: not found'`
    (the narrower pattern keeps out the unrelated pull flake, `lease does not exist: not found`).
  - *Confirm it is still dangling:* the error names two ids, `commit <X> to <Y>`. `<Y>` is the record
    every failing build reuses; `sudo docker builder du --verbose | grep -A8 '^ID: *<Y>$'` lists it while
    the bug is live (ci-runner-9 on 10-08: `[builder 17/20] COPY src/ src/`, usage count 34 = the
    original build plus 33 failed reuses). `<X>` never appears there. `sudo grep -c -a <X>
    /var/lib/docker/buildkit/containerd-overlayfs/metadata_v2.db` is a diagnostic only: the db is bbolt,
    and freed pages can keep old bytes.
  - *Why the obvious fix does nothing:* `docker builder prune -af` alone reclaimed 0 B on ci-runner-1.
    The working explanation, not proven, is that the image store pins the record and dockerd's BuildKit
    keeps it active until dockerd restarts. What is established is the repair below.
  - *Heal by hand* (runner idle — `pgrep -P $(systemctl show -p MainPID --value gitea-act-runner)` empty):
    `sudo systemctl stop gitea-act-runner` (drains a live job) → `sudo docker image prune -af` →
    `sudo systemctl restart docker` → `sudo docker builder prune -af` → `<Y>` is no longer listed →
    `sudo systemctl start gitea-act-runner`. Cost: the runner's warm images and
    cache (ci-runner-1 on 10-07: 43 GB images + 9.4 GB cache), re-pulled from the registry mirror.
- **Every job that uses one action (e.g. `actions/setup-node@v5`) fails in 1-2 s on ONE runner with
  `Unable to resolve v5: reference not found`, right after `git clone '…' # ref=v5`** (other jobs pass
  there, and the same job passes on a rerun that lands elsewhere): that runner's cached clone of the
  action is corrupt. act_runner keeps one go-git clone per action under `host.workdir_parent`
  (`work/<64-hex>/.git`), and a host that loses power while one is being fetched can leave an empty
  `pack-*.pack` + `.idx` pair. go-git then reads no refs at all. Seen on ci-runner-10 after the
  2026-11-04 power cut (all three ai-nodes, about 07:38:56 UTC): 4.5 h of failures, and a reboot does not
  fix it.
  - *Self-heal:* the reclaim drops such a clone when act_runner starts (its ExecStartPre; the journal shows
    `dropped corrupt action clone <hash> (<url>): <reason>`), and act re-clones it on the next job. A
    runner that is still failing has not restarted since the damage: `sudo systemctl restart
    gitea-act-runner` (drains a live job).
  - *Confirm by hand:* as `runner`, `git -C work/<hash> for-each-ref` lists nothing on the broken clone,
    and `sudo find /home/runner/act-runner/work -maxdepth 5 -path '*/.git/objects/pack/*' -size 0` names
    the empty files. `remote.origin.url` in the clone's `.git/config` says which action it is.
    The reclaim also catches a pack that is non-empty but cut short: a pack's last 20 bytes must equal the
    20 bytes before the last 20 of its `.idx`.
- **Jobs that install system packages fail at once on ONE runner with `E: dpkg was interrupted, you must
  manually run 'sudo dpkg --configure -a' to correct the problem`** (e.g. `npx playwright install --with-deps`;
  the same job passes on a rerun that lands elsewhere): an unattended-upgrade on that guest was cut off
  mid-configure (a hang or `qm reset` during the nightly run), leaving a package half-configured, and every
  later `apt`/`dpkg` refuses to run. Seen on cloud-ci-2 on 2026-10-12: `linux-image-6.8.0-146-generic` had
  been half-configured since the 2026-10-10 06:34 unattended-upgrade, and llm-router #100's CI failed on it.
  - *Confirm:* `sudo dpkg --audit` lists the package; `/var/log/dpkg.log` ends on `status half-configured`.
  - *Repair:* `sudo DEBIAN_FRONTEND=noninteractive dpkg --configure -a`. It is safe next to a running job, but dpkg
    does not wait for a held lock. If a job's apt step holds it, the command fails at once with `unable to lock the
    administration directory`. Wait for that step (`sudo fuser /var/lib/dpkg/lock-frontend` names the holder) and
    run it again. For a kernel package it finishes initramfs and grub. No reboot is needed: the guest keeps its running
    kernel and boots the new one next time. Afterwards `dpkg --audit` prints nothing.
  - *Sweep the pool* from the inventory, which `just cloud-runners` and `just gitea-runners` use too:
    `cd ansible && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" ansible cloud_gitea_runners:gitea_runners -b -m command -a
    'dpkg --audit'`. A healthy runner prints nothing. A stopped VM still in the inventory or a cloud runner offline at
    night shows as UNREACHABLE; a quarantined runner is out of the inventory (§9), so the sweep skips it. On 2026-10-12 only cloud-ci-2 was affected.
- **Every Playwright test of a job fails at `browserType.launch: Target page, context or browser has been
  closed`, on a freshly built runner only:** the browser cannot load its shared libraries. Jobs install them
  themselves (`npx playwright install --with-deps` through the runner's sudo), so a runner that has run such a
  job carries them, and a workflow that never installs them passes there. A fresh VM lacks them until
  something installs them. Seen on 2026-10-12: kartra-ai's `verify` failed on the new cloud-ci-14 because
  chrome-headless-shell could not load `libatk-1.0.so.0`.
  - *Confirm:* `sudo sh -c 'ldd /home/runner/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell' | grep 'not found'`.
    The glob must expand as root (`sh -c`): `/home/runner` is mode 0750, so the operator's own shell
    cannot list it, leaves the pattern literal, and `ldd` reports a missing file instead.
  - *Repair:* the `github_runner` role installs `github_runner_ci_job_packages` (`just cloud-runners` for
    cloud-ci-N, `just runners` for ci-runner-N).
    On a live runner, pause it in Gitea and wait until it is idle first. A non-interactive `apt-get` does not
    wait for a held dpkg lock: on Ubuntu 24.04's apt 2.8.3 it exits 100 at once with `Could not get lock
    /var/lib/dpkg/lock-frontend`. So an install that runs next to a job's own apt step fails that job.
- **`just runners` / a direct `ansible-playbook` does nothing ("skipping: no hosts matched"):** on WSL,
  `/mnt/c` is world-writable, so Ansible silently ignores `ansible.cfg` (and thus the inventory). The
  `just` recipes now set `ANSIBLE_CONFIG` explicitly; invoking `ansible-playbook` by hand needs
  `ANSIBLE_CONFIG="$(pwd)/ansible.cfg"` from the `ansible/` dir.
- **Role fails at `Enable + start qemu-guest-agent` ("A dependency job … failed"):** the VM was created
  with the agent disabled, so Proxmox never attached the guest-agent virtio-serial channel. Enable it +
  reboot (§4: `qm set <vmid> --agent enabled=1 && qm reboot <vmid>`), then re-run.
- **Docker/Compose jobs fail with `sudo: a password is required` (Python jobs still pass):** the
  `runner` user lacks passwordless sudo. Platform workflows `sudo` to install the pinned compose
  binary, start dockerd, free ports, and reclaim root-owned `_work`. The role installs
  `/etc/sudoers.d/90-github-runner` (`runner ALL=(ALL) NOPASSWD:ALL`); to fix a live runner:
  `echo 'runner ALL=(ALL) NOPASSWD:ALL' | sudo tee /etc/sudoers.d/90-github-runner && sudo chmod 0440 /etc/sudoers.d/90-github-runner` (sudoers is read per-call — no restart needed). Related symptom:
  `open ~/.docker/config.json: permission denied` → `sudo chown -R runner:runner /home/runner/.docker`.
- **Docker/Buildx jobs fail with `stat ~/.docker/buildx/instances: permission denied` or `EACCES …
  mkdir ~/.docker/buildx/certs` (Python jobs still pass):** a job ran `docker buildx` under `sudo` and
  left `~/.docker/buildx` **root-owned**; because the runner *VM* persists across ephemeral jobs, every
  later docker-build job on it then fails. `runner-reclaim.sh` now **self-heals** this — it runs as root
  before every job (`20-reclaim.conf` `ExecStartPre=+`) and does `chown -R runner:runner
  /home/runner/.docker` (plus `docker buildx rm --all-inactive` + `docker volume prune -af` to reap the
  named `buildx_buildkit_builder-*_state` volumes that `prune -f` skips and that otherwise fill the
  disk). To fix a live runner immediately: `sudo chown -R runner:runner /home/runner/.docker; sudo docker
  buildx rm --all-inactive --force; sudo docker volume prune -af`. Alert **CIRunnerDockerConfigRootOwned**
  fires if the self-heal ever fails to restore ownership.
- **`pull_request` runs of a bot-authored PR sit at `waiting` forever (never picked up, while the
  same workflows run fine for humans and on `push`):** this is NOT a runner/label/capacity problem.
  Gitea inserts `pull_request` runs for PRs opened by a **restricted** user (historically the AGit PRs
  that the AgentForge bots `agentforge-infra-bot` / `agentforge-ci-bot` opened, ADR 0019; both were retired
  on 2026-10-31 and hold no tokens, but any restricted author hits the same gate) in the *blocked* state — the same
  "approve first-time contributor" gate GitHub has — and only a repo writer's click on **Approve**
  on the run page (`/cchifor/<repo>/actions/runs/<id>`) releases it; every earlier bot run on ailab
  was approved by hand. There is no API route for that click in 1.26. To make bot PRs run without a
  human: give the bot **Actions: write** on the repo through an org **team with per-unit
  permissions** (Code: read, Actions: write — `CanWrite(TypeActions)` short-circuits the gate) rather
  than un-restricting the account (the restricted flag is what keeps the bot from browsing the
  estate's other repos). Check the state with
  `curl -s -H "Authorization: token $T" https://git.chifor.me/api/v1/repos/cchifor/ailab/actions/runs?limit=20`
  (status `waiting` on a `pull_request` event by the bot).
- **Runner not appearing:** check `journalctl -u actions.runner.cchifor-platform -n 100` on the VM —
  usually a bad App ID / installation ID, a key that isn't for this App, or the App missing
  `Administration: Read & write`. The wrapper logs `[ephemeral-runner] ERROR: …` on token failures.
- **(Gitea) `actions/github-script` / any node-based Gitea-API step fails with `HttpError: fetch failed`
  (intermittent, ~1 in 10 runs):** the runner mgmt LAN is **IPv4-only** (the IPv6/AAAA egress is dead),
  but `git.chifor.me` (Cloudflare) is **dual-stack**, so node/undici's Happy-Eyeballs races to the
  unreachable IPv6 and the whole fetch throws. `act_runner` and `curl` are unaffected — they fall back to
  IPv4. This is what silently broke `eval-nightly`'s "Eval nightly scores" issue upsert (masked by
  `continue-on-error`). **Two-part fix, both shipped:** (1) the `gitea_runner` role writes
  `precedence ::ffff:0:0/96 100` to `/etc/gai.conf` so getaddrinfo clients prefer IPv4; (2) node's
  Happy-Eyeballs ignores gai.conf, so github-script steps ALSO set
  `NODE_OPTIONS: --dns-result-order=ipv4first --no-network-family-autoselection` in the workflow to force
  IPv4-only (ipv4first alone is *not* enough — the parallel IPv6 attempt still races; verified 0/100
  failures across all 5 runners only with autoselection off). Check on a VM:
  `NODE_OPTIONS='--dns-result-order=ipv4first --no-network-family-autoselection' node -e 'fetch("https://git.chifor.me/api/v1/version").then(r=>console.log(r.status)).catch(()=>console.log("FAIL"))'`
  must never print FAIL. **Any new Gitea workflow with a node-based forge-API step needs the same
  NODE_OPTIONS.** (A separate Gitea-ism: issue create/addLabels/list-filter want int64 label **IDs**, not
  names — resolve name→id via `listLabelsForRepo`; see platform `eval-nightly.yml`.)
- **`tofu apply` hangs / VM unreachable:** the module sets `agent { enabled = false }` precisely so
  apply doesn't wait on a guest agent the minimal cloud image lacks (the role installs it later). The
  static IP comes from cloud-init, so if a VM is unreachable after apply, check cloud-init on the
  console (`qm terminal <vmid>` on the host) and that `runner_ssh_public_key` was set before apply.
- **`just runners` can't reach a host:** the VM must exist (§3) and the `runner_ssh_public_key`
  must match `~/.ssh/id_ed25519`; `just ping-runners` to isolate SSH vs config issues.
- **Canary fails `memory.max`:** the `20-reclaim`/unit drop-ins didn't apply — `systemctl daemon-reload`
  + re-run `just runners`. `MemoryMax` must be `10G` (10737418240 bytes). NB: `MemoryMax=10G` is the
  service **cgroup** cap, unrelated to the balloon floor below — don't conflate them.
- **Jobs OOM / "self-hosted runner lost communication" / exit 137 (cchifor/platform#620):** the
  Proxmox host is under RAM pressure and `pvestatd` ballooned the guest down toward its floor, starving
  the running job. The VM resource (`kubernetes/infra/runners`) pins the **balloon floor to 12 GiB**
  (`runner_memory_floating_mib = 12288`, was the bpg default 1 GiB) so a running guest can't drop below
  12 GiB, and the `github_runner` role adds an **8 GiB guest swapfile** (`swappiness=10`) so a peak
  spills to the VM's own disk instead of OOM-killing. Verify on a VM: `free -h` shows ~12 GiB+ and an
  8 GiB swap; on the host `qm config <vmid> | grep -E 'memory|balloon'` shows `memory: 24576` +
  `balloon: 12288`. To re-assert: the runner's saved plan and its apply (§3; the floor) + `just runners` (swap).
  (The module default is now 10240; see `runner_memory_floating_mib`.)
- **Stack lanes time out / `du` crawls / swap-in on a runner whose host sits at ~80% RAM (2026-11-16):**
  on such a host pvestatd never inflates a runner above its floor, so the floor IS the working size.
  ai-node1's runners sat at 10 GiB all day while node2's floated to 12-13.5 and node3's to 24, and a
  heavy job (workbricks' full profile, ~20 containers) lost its file cache and thrashed the host's one
  NVMe (ci-runner-9: 43% full IO pressure; node1 IO stall ~10x node3's). Check: `free -m` + `vmstat 1 5`
  (`si`, `bi`) + `/proc/pressure/io` in the guest, `/proc/pressure/io` on the host, and per-guest
  `pve_memory_usage_bytes` over a day. Fix: a per-runner floor in `runner_nodes[*].memory_floating_mib`
  (ci-runner-4/-9: 14336). Apply it live first, since `qm set --balloon` alone does not inflate a
  running guest at the 80% line: `qm set <vmid> --balloon 14336` then `echo 'balloon 14336' | qm monitor
  <vmid>`, then `sudo swapoff -a && sudo swapon -a` in the guest. `tofu plan` must then show No changes.
