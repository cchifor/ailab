# Runbook: dev-worker VMs (Claude Code + Codex)

Six interactive developer VMs (`dev-worker-1..6`; 5 and 6 since 2026-12-27) that run **Claude Code**
and **Codex** inside tmux, with the homelab claude-worker feature set ported to ailab's idiom: a
tofu module creates the VMs, the `dev_worker` Ansible role configures them. The first six were
`dev-worker-1..6`; vmids 4206 (2026-09-21) and 4203 (2026-09-23) were retired and the survivors re-slotted,
so slot ≠ vmid: dw3 is vmid 4204 and dw4 is vmid 4205 (`plans/2026-09-21-retire-dev-workers-3-6-plan.md`).
The two added on 2026-12-27 (vmids 4207, 4208) were created as slots 7 and 8 while 5 and 6 were still retired,
and renamed dev-worker-5 and dev-worker-6 on 2026-12-28 (owner decision; `moved.tf` in the module, and 7/8 went to
`RETIRED_SLOTS`). The old notes below that name dev-worker-5 or dev-worker-6 before 2026-12-27 mean the first VMs
of those slots (4205 until its re-slot, and 4206).

- tofu: `kubernetes/infra/dev-workers/`
- role: `ansible/roles/dev_worker/` · playbook: `ansible/dev-workers.yml`
- inventory group: `dev_workers` (`.8`–`.11`, `.45`/`.46`) · secrets: `ansible/secrets/dev-worker.sops.yaml`
- **Until dev-worker-5/6 have their ceremonies done** (AppRole secret-id, Gitea bot account; no Access
  app: the owner wants no public web terminal for them, LAN and SSH only, 2026-12-28), a play against the
  whole group cannot configure them. Leave them out:
  `cd ansible && SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey ansible-playbook dev-workers.yml --limit 'dev_workers:!dev-worker-5:!dev-worker-6'`
  (`just dev-workers` takes no `--limit`). Drop each host from the limit once its ceremony is done.

**The base spec is shared** — cores + ceiling + floor are module-wide scalars in
`kubernetes/infra/dev-workers/variables.tf` (`dev_worker_cores`, `dev_worker_memory_mib`,
`dev_worker_memory_floating_mib`); the `dev_worker_nodes` map carries identity plus three optional
per-worker overrides: `memory_floating_mib` (12 GiB floor on dw3 and 16 GiB on dw1 — node1 mitigation; dw1's was raised by hand and codified 2026-10-09 — and 8 GiB on dw2 and 6 GiB on dw4, node2),
`memory_mib` (unused since dev-worker-6's retirement; it carried the 12 GiB-ceiling POC, see below) and
`workspace_gb` (the `/workspace` disk: 225 GiB on dw2 since 2026-12-20, see "Growing one worker's `/workspace`").

| Host | Node | vmid | IP | Sizing |
|---|---|---|---|---|
| dev-worker-1 | ai-node1 | 4201 | 192.168.3.8 (Lab VLAN 3 since 2026-12-30, C1; was 192.168.0.8) | 8 vCPU / 16 GiB (**16** floor = ceiling, node1) / 60+128 GiB |
| dev-worker-2 | ai-node2 | 4202 | 192.168.3.9 (Lab VLAN 3 since 2026-12-30, C1; was 192.168.0.9) | 8 vCPU / 16 GiB (**8**–16 balloon, node2 floor) / 60+**225** GiB |
| dev-worker-3 | ai-node1 | 4204 | 192.168.3.10 (Lab VLAN 3 since 2026-12-30, C1; was 192.168.0.10) | 8 vCPU / 16 GiB (**12**–16 balloon, node1 floor) / 60+128 GiB |
| dev-worker-4 | ai-node2 | 4205 | 192.168.3.11 (Lab VLAN 3 since 2026-12-30, C1; was 192.168.0.11) | 8 vCPU / 16 GiB (**6**–16 balloon, node2 floor) / 60+128 GiB |
| dev-worker-5 | ai-node1 | 4207 | 192.168.3.45 (Lab VLAN 3 since 2026-12-30, C1; was 192.168.0.45) | 8 vCPU / 16 GiB (4–16 balloon, the uniform floor: ai-node1 has no room for more) / 60+128 GiB (2026-12-27 as dev-worker-7; renamed 2026-12-28) |
| dev-worker-6 | ai-node2 | 4208 | 192.168.3.46 (Lab VLAN 3 since 2026-12-30, C1; was 192.168.0.46) | 8 vCPU / 16 GiB (**8**–16 balloon) / 60+128 GiB (2026-12-27 as dev-worker-8, after ci-runner-10's retirement; renamed 2026-12-28) |

**Slot ≠ vmid since 2026-09-23.** The first **dev-worker-6** (ai-node3, 4206, 192.168.0.13) was **retired
2026-09-21** and **slot 3's original VM** (ai-node3, 4203) on **2026-09-23**, both to fund the second
testpool env node on ai-node3; the survivors were re-slotted the same day to close the numbering
gap — vmid 4204 (ex-dw4) is `dev-worker-3`/`.10` and vmid 4205 (ex-dw5) is `dev-worker-4`/`.11`
(`plans/2026-09-21-retire-dev-workers-3-6-plan.md` — the retirement/re-slot procedure, gates and
rollbacks live there). No dev-worker runs on ai-node3 any more.

> **IP renumber (consecutive .8–.11).** cloud-init fixes the IP at create and the tofu module has
> `lifecycle.ignore_changes = [initialization]`, so the live IPs were changed **in-guest** (not by tofu):
> per worker — add the new IP live, rewrite the address in `/etc/netplan/50-cloud-init.yaml`, write
> `/etc/cloud/cloud.cfg.d/99-disable-network-config.cfg` (`network: {config: disabled}`) so cloud-init
> won't revert it, then `netplan apply`. The map IPs above are kept in sync as documentation.
>
> **Learned at the 2026-09-23 re-slot (4204 → dev-worker-3/.10, 4205 → dev-worker-4/.11):**
> (1) the third edit — `qm set <vmid> --ipconfig0 … --name <slot>` + `qm cloudinit update` — gives
> the guest a NEW cloud-init instance-id, so the next boot re-runs the per-instance modules: cloud-init
> **regenerates the SSH host keys** and, with `preserve_hostname: false`, sets the hostname from the
> VM name. Set `--name` together with the address, expect `REMOTE HOST IDENTIFICATION HAS CHANGED`
> on the first SSH after the reboot, confirm the identity out of band (`ip neigh show <ip>` on the
> PVE host must be the VM's `net0` MAC; `/etc/machine-id` unchanged) and only then re-pin
> `known_hosts` — on the workstation AND in the WSL converge clone (`ansible.cfg` has
> `host_key_checking = True`). (2) A converge of a host whose `openbao-agent` was stopped on
> purpose fails at "Check that the vault is reachable under this host's own AppRole" (`cred list`
> needs the agent's token) before the play-end handler would start the agent: once the new
> credentials are in place, `systemctl enable --now openbao-agent` by hand, then converge.
> `enable --now` is the un-quiesce — it reverses both halves of the `disable --now` below (enabled
> at boot again AND started); `start` alone would leave the unit disabled after the next reboot.
> `systemctl mask` is not available for these units (they live in `/etc/systemd/system`);
> `disable --now` plus the disabled daily converge is the quiesce.

## The operator VM (`dev-operator`)

The VM the operator session runs on instead of the owner's workstation (2026-12-27, owner decision):
`dev-operator` (created as `operator-1`, renamed 2026-12-28), vmid 4210 on ai-node2, `192.168.2.13` on the
Infra VLAN 2 since C2 (user `c4`). The same tofu module and base image as the dev workers
(`role = "operator"` in `dev_worker_nodes`, tag `operator`), but **not a dev-worker slot**:

- `scripts/check-slot-enumerations.py` counts only `dev-worker-N` keys, so it is outside the slot
  lists (OpenBao dev-worker roles, platform access, helmtest, per-slot Gitea logins).
- Inventory group `operators`, not `dev_workers`. The `dev_worker` role refuses any hostname that is
  not `dev-worker-N`, and none of the fleet features belong on this VM: no shared LAN web-terminal
  password, no public `dwN.chifor.me` tunnel, no platform observer, no helmtest namespace, no
  dev-worker OpenBao policy. SSH only, with keys.
- On `Infra` by a hand retag (`infra_vlan_guests`, `kubernetes/infra/dev-workers/infra-vlan.tf`). The
  undo is by hand too, in the move's order:
  1. On the guest, still running: the netplan back to Home, not applied:
     `sudo sed -i -e 's#"192\.168\.2\.13/24"#"192.168.0.13/24"#' -e 's#via: "192\.168\.2\.1"#via: "192.168.0.1"#' /etc/netplan/50-cloud-init.yaml && sudo netplan generate`.
     Then `sudo grep -rn '192\.168\.' /etc/netplan/` shows only `"192.168.0.13/24"` and `via: "192.168.0.1"`.
  2. On ai-node2: `qm set 4210 --ipconfig0 ip=192.168.0.13/24,gw=192.168.0.1 --name dev-operator`, then
     `qm cloudinit update 4210`.
  3. A graceful stop: `qm shutdown 4210 --timeout 180`, until `qm status 4210` says `stopped`.
  4. While it is stopped: `qm set 4210 --net0 virtio=BC:24:11:A9:3E:2E,bridge=vmbr0,firewall=0` (no tag),
     then `qm start 4210`.

  The same change takes `dev-operator` out of `infra_vlan_guests`: otherwise a full apply of the module
  retags the NIC to VLAN 2.
- Its guest configuration is `ansible/dev-operator.yml` (role `dev_operator`, `just dev-operator`), never
  `just dev-workers`. The role imports `dev_worker`'s task files one by one for the same tool set as a dev
  worker (packages, Docker, tmux, Node, Claude Code, Codex, the toolchains, kubectl/helm/k9s, gh), and
  never its fleet files (web terminal, tunnel, jobs, the dev-worker OpenBao plumbing, the
  per-slot Gitea identity). `scripts/tests/test_dev_operator_role.py` holds both lists. Its tmux sessions
  are a dev worker's (owner, 2026-12-29): the auto-attach `main` session and the 7-window `sessions`
  dashboard that `claude-dashboard.service` builds at boot (`dashboard.yml`, toggle
  `dev_worker_enable_dashboard`, on in `group_vars/operators.yml`; `just dev-operator -t dashboard`;
  what each window shows here is in the next point). On top, it installs
  talosctl (the cluster's version), tofu, sops, age and just, pinned with checksums in
  `ansible/roles/dev_operator/files/operator-tool-manifest.json`, and ansible for `c4` through pipx, at the
  CI converge venv's pin, and `python3-paramiko` from the Ubuntu archive for `scripts/node-ssh.py`
  (`dev_operator_apt_packages`; the dev workers' base packages do not carry it). The firewall opens SSH and
  node_exporter only.
- What the `sessions` dashboard's windows show on this VM (`ansible/roles/dev_worker/files/claude-dashboard.sh`):
  - `home` (a shell in `/workspace/c4`), `system` (htop), `docker` (oxker; c4 is in the docker group) and
    `cheats` (the two cheatsheets `dashboard.yml` installs) work as on a dev worker.
  - `jobs` follows the whole system journal. There are no `claude-job@` units here (`dev_worker_enable_jobs`
    is off), so `journalctl -u "claude-job@*.service"` exits with no matching unit and the window falls back
    to `sudo journalctl -f` (c4 has passwordless sudo). A dev worker whose journal holds no job yet shows
    the same (dev-worker-1 on 2026-12-29).
  - `github` shows nothing until c4 logs in to GitHub with `gh auth login`, the dev workers' one-time step
    above (on 2026-12-29 `gh auth status` failed here). gh-dash has no GitHub token, and the
    gh-actions-fleet pane prints only its `cchifor/platform` header (it sends gh's errors to /dev/null).
  - `cluster` shows its retry probe ("k9s exited (retrying in 2s)" and kubectl's error) every 2 s. The
    window reads `~/.kube/config`, and this VM has none: its kubeconfig is `$KUBECONFIG` (below), and the
    role links nothing of the admin set to `~/.kube/config`.
  - `cpu_priority.yml` is not imported, so the unit runs at the default CPU and IO weights. On a dev
    worker it gets 10 times the default, so that it stays responsive under load. The unit's
    `After=ttyd.service` names a unit this VM does not have, and systemd ignores that ordering.
- Owner decision 2026-12-28: it logs in to the forge as `workstation-bot` (the operator session's login,
  moving with the session) and holds the full admin set: the cluster kubeconfig, the talosconfig, the SOPS
  age key and the tofu credentials. The VM's own bao agent (AppRole `dev-operator`) renders all of it
  from its one OpenBao document, `af/operator-hosts/dev-operator`, into the fixed directory
  `/var/lib/ailab-admin` (root:c4 2750, files 0640 root:c4: c4 reads them and can change, move or replace
  nothing there). c4 has passwordless sudo and is in the docker group, so c4 is root-equivalent and no file
  mode holds against c4 itself: the guarantee is against ordinary tools and processes running as c4 without
  root (git, kubectl, talosctl, editors), which cannot write a rendered secret anywhere else or replace the
  directory or a file, and not against c4 using sudo or docker.
  Nothing is rendered into a home directory, and nothing is copied onto the VM by hand.
  `~/.git-credentials` is a link to the rendered Gitea login. The admin set's paths and the enrolment ceremony are in
  [openbao-dev-workers.md, "The operator VM (dev-operator)"](openbao-dev-workers.md#the-operator-vm-dev-operator).
  `KUBECONFIG`, `TALOSCONFIG` and `SOPS_AGE_KEY_FILE` point at the rendered files. In each checkout listed in
  `dev_operator_ailab_checkouts` (`host_vars/dev-operator.yml`), `kubernetes/infra/_out/` gets links to
  them and to the talosctl client (`talosctl-1142.exe`, the name `scripts/talos-upgrade-node.sh` looks for).
  Each VM tofu module gets `zz-pve-credentials.auto.tfvars`, which sets `pve_api_token` and
  `pve_ssh_key_path`. The Cloudflare token is a file: `export CLOUDFLARE_API_TOKEN="$(cat /var/lib/ailab-admin/cloudflare-api-token)"`. The files are read-only for c4, so `kubectl config use-context` and the like get "permission denied": use `--context` and other flags.
  `~/.ssh/id_ed25519` becomes a link to the Proxmox SSH key when the VM has none.
- Models (owner, 2026-12-29: "op1 like the dev workers must use the llm router key for models access, not direct
  logins"): no `claude /login` and no `codex login` on this VM. Codex runs on the LLM router as on the dev workers
  ("Codex through the router" below; `dev_worker_codex_router_enabled: true` in `group_vars/operators.yml`), with the
  VM's own key `key_ba5dcb3ab9e6`. The key is field `llm_router_codex_key` of the operator's document, which the bao
  agent renders to `/var/lib/ailab-admin/llm-router-key`. There is no `cred` here, so
  `dev_worker_codex_router_key_file` selects the helper that reads that file (`codex-router-key-file.j2`, no cache:
  the file keeps its last render through an OpenBao outage). `just dev-operator -t openbao,codex`.
  `pi` runs on the same key and route ("Pi on PATH" below; the Pi runtime only, no `local-agent`):
  `just dev-operator -t pi`.
  Claude Code has no model access here yet, because the router refuses unmodified Claude Code (2.1.358). Probed on
  2026-12-29 with this key through `pool-claude`
  (`ANTHROPIC_BASE_URL=https://router.chifor.me`, `X-Router-Route: pool-claude`, `apiKeyHelper`):
  - Its request is refused with `400 UNSUPPORTED_MESSAGES_REQUEST` ("thinking, context_management", then its
    mid-conversation environment block), and its full model ids with `MODEL_NOT_SUPPORTED`.
  - With thinking, experimental betas and the full model ids switched off on the client, the seat still refuses
    with `UNSUPPORTED_SEAT_REQUEST`: provider-claude accepts Claude Code's `anthropic-beta` header and `metadata` only
    with `clientHints: keep`, and that needs `promptCache`; the explicit controls need `thinking` and
    `contextManagement` on.
  - Those four provider-claude settings are a router change for every `pool-claude` client, an owner decision. The
    dev workers' Claude Code still uses their own claude.ai logins.
- First converge (from a machine with the age key and ansible, after the enrolment ceremony):
  `just dev-operator`. A `--check` run on a fresh VM stops at the first task that needs what an earlier
  task would have installed, so `--check --diff` is the preview for later changes. Then clone ailab as `c4` into
  `~/work/home/ailab` and run `just dev-operator -t admin-links` to link the admin set into it. Re-run it
  after a re-clone. The run fails closed before it changes the agent if the AppRole pair is missing. If
  the agent cannot render every file, the run stops the agent and names the file, path or field (never a value).
- `ansible/roles/dev_operator/tests/test-dev-operator.sh` converges the tools and renders the admin set
  through a real bao agent, under the provision Job's own policy, in a throwaway container. It is not in a
  workflow yet: its header gives the command.
- Sizing: 6 vCPU with a CPU weight of 400, 16 GiB ceiling with a 12 GiB floor, 60+128 GiB. On
  2026-12-27 no VM on ai-node2 set `cpuunits`, so each ran at the cgroup-v2 default of 100, a quarter of
  dev-operator's weight. On cgroup v2, PVE writes `cpuunits` straight into the VM's `cpu.weight` (unset = 100;
  the 1024 default is cgroup v1's): `cat /sys/fs/cgroup/qemu.slice/<vmid>.scope/cpu.weight` on the host shows it. Check `qm config <vmid> | grep cpuunits` on the neighbours before changing it.
  On a host at the 80% balloon target the floor is what the VM really gets.
- `scripts/oom-protect-guests.sh` does not list vmid 4210, on purpose: it keeps the default score, so
  a host OOM takes a runner or a dev worker before it.
- Created on 2026-12-27 at 12:08Z by a targeted apply
  (`-target='proxmox_virtual_environment_vm.dev_worker["operator-1"]'`, the key before the rename, from a saved plan) on dev-worker-4,
  never from the owner's workstation (its RAM is faulty). At that point cloudlab's VM 6109 (the retired
  `cloud-ci-9`) was stopped and nothing answered ARP for `.13`. cloudlab destroyed 6109 at 13:08Z.
  A plan of the whole module is not a no-op yet: see the known lines below.

## State and known plan lines (since 2026-12-27)

The module's state is on dev-worker-4, in `~/vm-apply-20261227/ailab/kubernetes/infra/dev-workers/terraform.tfstate`.
Copies taken before and after each 2026-12-27 apply are in `~/vm-apply-20261227/state-backup/`. The state was moved there,
not copied. The workstation copy is renamed `terraform.tfstate.moved-to-dev-worker-4-20261227` (read-only, next to a
`STATE-MOVED-TO-DEV-WORKER-4.txt` note), so a plan on the workstation starts from no state and would try to create
every VM. Never rename it back: it predates the 2026-12-27 applies, so a plan from it would create dev-operator,
dev-worker-5 and dev-worker-6 (then operator-1, dev-worker-7 and dev-worker-8) again. `just dev-workers-plan` and `just dev-workers-apply` refuse to run without a
state they can confirm (valid JSON with a non-empty top-level `resources` list). They also refuse in a directory
that holds a `terraform.tfstate.moved-to-*` file or a `STATE-MOVED-TO-*` note, so neither a copy back nor a rename
back passes (`scripts/require-tofu-state.sh`). The same
holds for `kubernetes/infra/runners` and cloudlab's `kubernetes/infra/ci-runners`, which have no such recipe in
this repo. The 2026-12-27 runs used OpenTofu 1.12.2 in Docker on dev-worker-4, from a wrapper that is not in this repo,
with the connection variables on the command line and bpg/proxmox 0.127.0 from the lock committed with
dev-worker-7/8 (#2803; now dev-worker-5/6). The recipes therefore do not run there as they stand. The guard is for every other checkout.

**Which copy counts.** A second copy of the three states and `state-backup/` has been on dev-operator (then operator-1) since
2026-12-27 13:18Z, in `~/tofu-state-20261227/` (same paths, sha256 checked on both sides). Until a dated handover:
- dev-worker-4's copy is the only one to plan and apply from.
- dev-operator's copy is a backup. Re-sync it after every apply, and check that its serial and sha256 match.
At the handover (after the operator session moves to dev-operator), dev-operator's copy becomes the one to use.
dev-worker-4's copy is then renamed `terraform.tfstate.moved-to-dev-operator-<date>`, with a
`STATE-MOVED-TO-DEV-OPERATOR.txt` note beside it, as the workstation's was, and the handover is recorded here. An apply from the copy that does not count makes the two copies diverge, and a later
apply from the stale one would create or destroy VMs again. Both copies live on VMs that this same state manages.
An apply that replaces dev-worker-4 or dev-operator takes that VM's copy with it, so bring the other copy up to date
first.

A whole-module plan with `-refresh=false` shows these known lines. None of them changes a VM:

- `dev-worker-2`: memory `floating` 4096 -> 8192, and the workspace disk 128 -> 225. State-only drift from
  8b601dccd; clear with a -refresh-only apply under the normal tofu credential later. The VM already has
  both (`qm config 4202`: balloon 8192, scsi1 225G).
- `dev-operator`, `dev-worker-5`, `dev-worker-6` (named operator-1, dev-worker-7, dev-worker-8 when measured): `+ pool_id = "ailab"` and `cpu { + flags = [] }`. Provider
  read-back drift after create (pool_id / cpu.flags); clear under the normal tofu credential later. All
  three are in pool `ailab` (`pvesh get /pools/ailab`). bpg 0.127 stored `pool_id = ""` and no `cpu.flags` at
  create, where dev-worker-1..4, created by an older provider, carry `ailab` and `[]`.

`dev-worker-3`'s live `cpuunits: 200` shows no diff: its entry leaves `cpu_units` null, and null leaves the weight
to PVE. Until those lines are cleared, apply a new or changed VM by `-target`, from a saved plan checked to hold
only that VM's change. The recipes do only that: `just dev-workers-plan <name>` saves and shows that VM's targeted
plan (`kubernetes/infra/dev-workers/<name>.tfplan`, with `<name>.tfplan.meta` beside it: the commit, the working tree
and the time it was planned from), and `just dev-workers-apply <name>` applies that saved file and nothing else, and
removes the file and its meta once the apply has started, however it ends (so a retry after a failed or interrupted
apply is a new plan, read first). It refuses without the file or its meta, and refuses a stale plan: one planned at another commit, from a working tree
that has changed since, or more than 30 minutes ago (`tfplan_max_age_min` in the justfile). Then plan again and read
it. There is no whole-module apply recipe.

**Renaming a VM (2026-12-28: dev-worker-7/8 -> dev-worker-5/6, operator-1 -> dev-operator).** A `moved` block
(`moved.tf`) turns the map-key change into a move plus an in-place `name` update. One saved plan targets every
new address (a moved instance left out of the targets is an error); apply it only if it shows the moves, 0 to
add, 0 to destroy, and the name updates plus the known lines above. Proxmox regenerates the cloud-init drive at
every cold start, so once the new name is applied the next start of the VM, planned or not, gives it a new
instance-id: a new hostname, new SSH host keys, the per-instance modules again. Straight after the apply, one VM
at a time: `qm cloudinit update <vmid>`, `qm reboot <vmid>`, check that `ip neigh show <ip>` on the host is the
VM's `net0` MAC and `/etc/machine-id` is unchanged, then re-pin `known_hosts` (IP renumber, above). Re-sync the
backup state copy before the VM that holds it reboots, and compare serial and sha256 after.

## VLAN move (C1): Home → Lab, one guest at a time

Owner decision 2026-12-29. Fifteen ailab guests move from `Home` (`192.168.0.N`, untagged on `vmbr0`) to `Lab` (VLAN 3,
`192.168.3.N/24`, gateway and DNS `192.168.3.1`), with the same host number: `ci-runner-1..6` and `-9`,
`reviewer-1/2`, `dev-worker-1..6`. cloudlab's seventeen CI runners (`cloud-ci-*`) move the same way, from cloudlab's
tree ("Cloud runners (cloudlab)", below), and `cloud-ci-18`, never started, goes first. `dev-operator`,
`relay-worker-1`, the Talos nodes, the registry, the edge VIP, the Proxmox and cloud hosts, and cloudlab's
`cloud-exec-1/2`, `cloud-llm-3` and `constantin-win-01` stay on `Home`. The addresses are in `docs/network-plan.md`
(the Lab table); each Home row keeps its address until that guest's checks below pass. It is the IP renumber above
(three edits, a new instance-id) plus the NIC tag.

**Order** (the C1 spec's): first the controller test, `cloud-ci-18` booting on VLAN 3 ("cloud-ci-18 first", below);
then the other cloudlab runners, per host, each drained first; then one canary ailab runner, then the other ailab
runners, then the reviewers, then the dev-workers. Not
`ci-runner-1` as the canary: it was the dsh validator pin (`ansible/roles/dsh_validator_pin` asserted
`ansible_host == '192.168.0.14'`), so it moves with the pin's removal (dsh is retired; `dsh.md` § "The conductor
validator image pin on ci-runner-1"). `kubernetes/apps/apps/dsh/conductor.runtime.json` still names `192.168.0.14`:
dsh's own config goes with the dsh retirement. `ci-runner-2` (4102, ai-node2) is a plain one. The first tagged guest on each
Proxmox host is a first for that host (step 8), so take the first guest of ai-node1 and ai-node3 as slowly as the
canary. `dev-worker-4` holds the runners' and dev-workers' tofu state (above): move it last ("dev-worker-4, last",
below).

### Before the first guest

- **The edge admits Lab** (`kubernetes/edge/hostnames.yaml`, `trusted_sources.allow`), or every moved guest gets 403
  from git, router and relay at the VIP. The merge rolls the `edge-proxy` DaemonSet (the ConfigMap's hash suffix):
  tell the operator first. Check: `kubectl --context admin@ai -n edge get configmap -o yaml | grep -c '192.168.3.0/24'`
  is not 0, and `kubectl --context admin@ai -n edge rollout status ds/edge-proxy` is done.
- **The home network side is done** (`cchifor/home`, each write on the owner's yes): network `Lab` and its zone
  rules, and the hypervisor ports (core 21/22/23 for ai-node1/2/3; core 16, 1 and 2 for cloud1/2/3) carrying `Lab`
  tagged beside `Home` untagged, and no other tag.
- **The host's switch port.** Every host with a moving guest (ai-node1..3 on core 21/22/23, cloud1..3 on core 16, 1
  and 2) hangs off the core switch, whose port form for C1 was measured on 2026-12-29 (the home network's own
  records). A host on an access switch takes no `Lab` guest in C1.
- **The Gitea webhook allow** (`kubernetes/apps/apps/gitea/gitea.yaml`, `ALLOWED_HOST_LIST`, the reviewers' Lab /32s)
  comes in a pull request of its own, merged before the first reviewer moves. Its merge rolls Gitea: give the
  dev-workers the usual 10-minute notice before the merge, and merge it outside any guest's move (not between a guest's
  step 5 and its checks).
- **The bridges of ai-node1..3 are not VLAN-aware.** The C1 spec read this on cloudlab's cloud1–3, not here, so read it
  on each host: `cat /sys/class/net/vmbr0/bridge/vlan_filtering` → `0` and `grep -n vlan-aware /etc/network/interfaces`
  prints nothing. If a host says `1`, step 8 does not hold there (Proxmox then tags the guest's port on `vmbr0` and
  the uplink must carry VID 3 in the bridge's VLAN list): stop and plan that host apart.
- **A guest is on `Lab` in the tree only once its name is in `lab_vlan_guests`.** Each module (`kubernetes/infra/runners`,
  `kubernetes/infra/dev-workers`, `kubernetes/infra/reviewers`, and cloudlab's `kubernetes/infra/ci-runners`) has
  one committed list, the default of `lab_vlan_guests` in its `lab-vlan.tf`, empty at the C1 merge. A listed guest
  gets `vlan_id = 3` and `192.168.3.<its host number>/24` via `192.168.3.1`; every other guest keeps exactly its
  entry's Home values (its `192.168.0.N`, no tag). So the tree matches the VMs at every moment: with the list empty a
  plan of the module changes no guest's network, and an unrelated apply (a quarantine, a memory or disk change, even
  a whole-module one) re-tags nothing. A guest's move is a small PR that adds its one name (step 2),
  then its targeted saved plan and apply (steps 6 and 7); its undo is the PR that takes the name out (step 12).
- **One guest at a time.** One name per list PR, and the next PR only after the previous guest's checks (step 11).
  Between the merge of a guest's PR and its apply, the tree says `Lab` for a guest that is still stopped on `Home`,
  so merge it only once that guest is stopped (step 5), apply it straight after, and run no other apply of that module
  in between. Every apply in this section is `-target` on that one guest, from a saved plan, never a bare `tofu apply`:
  `just dev-workers-apply <name>` applies only the saved plan of `just dev-workers-plan <name>`, and cloudlab's
  `just ci-runners-apply <name>` only that of `just ci-runners-plan <name>`. A whole-module `plan` changes nothing.
- **A plan for an unmoved guest shows no `vlan_id` line.** Its entry is Home and it is not listed, so a targeted plan
  for it (a `started = false` quarantine, a memory or disk change) carries none. One that does means the tree lists
  it: do not apply; find out why first.
- **Where tofu runs.** The runners' and dev-workers' state (and cloudlab's `ci-runners` state) is on `dev-worker-4`
  ("Which copy counts", above), and `dev-worker-4` moves. It is on `Lab` (`192.168.3.11`) since 2026-12-30, so its
  tofu needs tcp/8006 and tcp/22 to the Proxmox hosts' Infra addresses: ai-node1–3 at `192.168.2.2`–`.4` (since C2,
  2026-12-30; `192.168.0.2`–`.4` before) and cloudlab's cloud1–3 at `192.168.2.20`–`.22` (since C3, 2026-12-31;
  `192.168.0.20`–`.22` before). The C1 flow list does not grant that (its rule 7 is for `.13` only), and today
  tofu from `dev-worker-4` is blocked: on 2026-12-31 at 13:45Z, with all three cloud hosts up, it could open none of
  `192.168.2.2`, `.20`, `.21` or `.22` on tcp/8006 or tcp/22. Its own move also stops it in the middle of its own
  apply: "dev-worker-4, last", below.
- **Address-bound config that follows a guest** is not in the C1 commits, so give each its own change before or with
  that guest's move: `inventory/hosts.yml` `ansible_host` (until then a converge needs `-e ansible_host=192.168.3.N`),
  the monitoring Endpoints (`ci-runner-node`, `dev-worker-node`, `reviewer-node` in
  `kubernetes/apps/infrastructure/monitoring/*-node.yaml`; silence the guest's TargetDown during its move), Gatus,
  the `dw1`–`dw4` edge backends and cloudflared rules, `scripts/check-ci-runners.py`, and `edge_lan_resolver_server`
  (`192.168.0.1`; `192.168.3.1` for the moved groups).

### Per guest

Where each step runs: on the guest's Proxmox host as root (`python scripts/node-ssh.py <host> "<cmd>"`), in the guest
over SSH from `Home` (the workstation or `dev-operator`), and tofu from the state copy that counts ("Which copy
counts", above), with the wrapper the 2026-12-27 applies used. `<vmid>`, `<name>`, `<host>` and `N` are the guest's row
in the Lab table. `<module>` and `<address>` are `runners` and `proxmox_virtual_environment_vm.runner["<name>"]`, or
`dev-workers` and `proxmox_virtual_environment_vm.dev_worker["<name>"]`. The reviewers have no state: "The reviewers",
below. The order inside each guest: its list PR is opened and reviewed first (step 2), merged once the guest is
stopped (step 5), and the plan and apply recipe follow at once (steps 6 and 7).

**Why this order.** The tag is the step that takes the guest off `Home`. It comes last, from tofu, with the guest
stopped, so the start that follows is the guest's first boot on `Lab`, with its netplan and `ipconfig0` already
saying `192.168.3.N`. What the modules (`kubernetes/infra/{runners,dev-workers}/main.tf`) do:
- `network_device.vlan_id` is not in `ignore_changes`, so a targeted apply re-tags exactly the VM it targets. On a
  running VM, PVE's network hotplug (its default; neither module sets `hotplug`) puts the new tag on the NIC at once,
  while the guest still holds `192.168.0.N`: it drops off both networks, mid-job. So the guest is stopped before
  the plan.
- Neither module sets `started`, so it is bpg's default `true`, and bpg refreshes it from the VM's live status (as
  `docs/runbooks/ci-runners.md`'s quarantine steps and `kubernetes/infra/registry-lxc/main.tf` record). With the guest
  stopped, the plan shows `started = false -> true` beside the tag, and the apply writes the tag into the stopped
  VM's config, then starts it. That `started` line is the proof that the guest is stopped.
- `initialization` is in `ignore_changes`, so tofu never writes `ipconfig0`. `qm set <vmid> --ipconfig0 ... --name
  ...` plus `qm cloudinit update <vmid>` is therefore the one hand step on Proxmox. It is done while the guest still
  runs and changes nothing until the next boot, which is the apply's start.
- The runners module sets `reboot_after_update = false`. The dev-workers module keeps bpg's default `true`, so bpg
  may reboot a dev worker once more right after starting it, inside the same apply. Step 8 and the ones after it
  start once the apply has returned.

0. **Quiesce.** A runner: set it `disabled` in Gitea and wait for its running job to end. A reviewer: no review in
   flight (its journal). A dev worker: the slot's sessions parked, nothing long-running. *Undo:* clear `disabled`, or
   resume the sessions.
1. **Record** (keep the output for the undo): on the host `qm status <vmid>` and `qm config <vmid> | grep -E
   '^(name|net0|ipconfig0|onboot):'` (the MAC is in `net0`); in the guest `cat /etc/machine-id; ls
   /etc/cloud/cloud.cfg.d/; ip -br addr; ip route`, and `sudo cp /etc/netplan/50-cloud-init.yaml
   /root/50-cloud-init.yaml.home`. *Undo:* nothing to undo.
2. **The list PR.** A pull request that adds `"<name>"` to the default of `lab_vlan_guests` in
   `kubernetes/infra/<module>/lab-vlan.tf`, and nothing else; its entry in `variables.tf` keeps its Home values (the
   module derives `192.168.3.N` from its `ip = "192.168.0.N"`). Get it reviewed now, and merge it at step 5, once the
   guest is stopped. The state copy's checkout then moves to that `main`: `git log -1 --oneline` there, and `grep -n
   lab_vlan_guests kubernetes/infra/<module>/lab-vlan.tf` names the guest. Moving the checkout leaves the state alone
   (`*.tfstate` is gitignored). *Undo:* before the merge, close the PR; after it, step 12.
3. **Netplan, in the guest, not applied.** In `/etc/netplan/50-cloud-init.yaml` change `192.168.0.N/24` to
   `192.168.3.N/24` and the gateway (`via:` or `gateway4:`) `192.168.0.1` to `192.168.3.1`; leave the match, the name
   and the nameservers. `sudo netplan generate` checks the syntax. Do **not** `netplan apply`: the NIC is still
   untagged, so the new address cuts the session. Which file boots depends on step 1's
   `99-disable-network-config.cfg`: present (the 2026-09 in-guest renumbers wrote it), this file is what boots;
   absent, cloud-init renders the network again from `ipconfig0` at the next boot (new instance-id). After step 4
   both say `192.168.3.N`. *Undo:* `sudo cp /root/50-cloud-init.yaml.home /etc/netplan/50-cloud-init.yaml && sudo
   netplan generate`.
4. **ipconfig0, on the host** (the hand step): `qm set <vmid> --ipconfig0 ip=192.168.3.N/24,gw=192.168.3.1 --name
   <name>`, then `qm cloudinit update <vmid>`. `qm cloudinit dump <vmid> network` must show `192.168.3.N/24` and
   gateway `192.168.3.1`, and nothing on `192.168.0`. The guest keeps its address until its next boot. *Undo:*
   `qm set <vmid> --ipconfig0 <step 1's value> --name <name>`, then `qm cloudinit update <vmid>`.
5. **Stop the guest:** `qm shutdown <vmid> --timeout 180` (Ubuntu answers ACPI), then `qm status <vmid>` →
   `stopped`. A power action, not config: step 7's apply starts it again (`started` is `true` in the module). Then
   merge step 2's PR, and move the state copy's checkout to that `main`. *Undo:* step 12. From here on the guest comes
   back only through it.
6. **The targeted plan, saved**, from the state copy's checkout:
   `tofu -chdir=kubernetes/infra/<module> plan -target='<address>' -out=<name>.tfplan`, then
   `tofu -chdir=kubernetes/infra/<module> show <name>.tfplan`. In a checkout where a plain `tofu` runs (the recipes do
   not use the 2026-12-27 wrapper), `just dev-workers-plan <name>` is this step for a dev worker and `just
   dev-workers-apply <name>` is step 7, with the same file; the runners module has no recipe. Read it all before
   applying it (it is the plan an interactive apply would ask you to say `yes` to):
   - `Plan: 0 to add, 1 to change, 0 to destroy.`, and the one change is `<address>` `will be updated in-place`;
   - inside it, `network_device` `vlan_id = 0 -> 3` and `started = false -> true`, and nothing else: no `name`,
     `memory`, `disk`, `mac_address`, `bridge`, and no other resource. dev-worker-5 and -6 alone also show the two
     known read-back lines (`+ pool_id = "ailab"`, `cpu { + flags = [] }`; "State and known plan lines", above),
     which change no VM;
   - no `started` line means the guest is running and the apply would re-tag it live: do not apply; stop it (step 5)
     and plan again. Any other line: do not apply; find out why first.

   *Undo:* delete the plan file (and its `.meta`, if the recipe wrote one).
7. **Apply the saved plan:** `tofu -chdir=kubernetes/infra/<module> apply <name>.tfplan`, straight after reading it.
   It writes `tag=3` into the stopped VM's `net0`, then starts the VM: its first boot on `Lab`, with step 4's new
   instance-id. Then on the host: `qm config <vmid> | grep ^net0` shows step 1's MAC, `bridge=vmbr0` and every other
   option as before, plus `tag=3`; `qm status <vmid>` → `running`. If the apply fails or is interrupted, do not run
   it again: plan again (step 6) and read it before any retry. It shows what is left: `No changes.`, or the part the
   apply did not reach (`started = false -> true` alone if the start did not happen); any other line, do not apply.
   Never apply the old plan file again. (The apply recipes remove the saved plan and its meta once the apply has
   started, however it ends, and refuse a stale saved plan: another commit, a changed working tree, older than 30
   minutes; and tofu refuses a saved plan once the state has changed.) *Undo:* step 12.
8. **The first tagged guest on a host.** The bridges are not VLAN-aware (checked above), so the first tagged start on
   a host makes Proxmox create `vmbr0v3` and the uplink's `.3` sub-interface: a host network change. After the first
   apply on each host, check `ip -br link | grep -E 'vmbr0v3|\.3@'` and that the host's own address is unchanged
   (`ip -br addr show vmbr0`). The host gets no address on `Lab`. *Undo:* none needed: the bridge has no address and
   carries nothing once no tagged guest is left.
9. **The MAC check, before trusting SSH.** The host has no `Lab` address, so the MAC check is done on the host's
   bridge and at the gateway: on the host `bridge fdb show dev tap<vmid>i0 | grep -i <MAC>` (the VM's tap carries
   its MAC), and the gateway's neighbour entry for `192.168.3.N` is that MAC (UniFi controller, network `Lab`, client
   list; read only). If cloud-init's key fingerprints show on the VM console (Proxmox UI → the VM → Console), they
   must match `ssh-keyscan -t ed25519 192.168.3.N | ssh-keygen -lf -`. *Undo:* step 12 (a MAC that does not match is
   a failed check: do not SSH in).
10. **SSH host keys.** The new instance-id made cloud-init regenerate them, so the first SSH to `192.168.3.N` meets an
    unknown key, and `192.168.0.N`'s pinned key is stale. Only after step 9: `ssh-keygen -R 192.168.3.N`, then
    `ssh-keyscan -t ed25519 192.168.3.N >> ~/.ssh/known_hosts`, on the workstation (Windows and the WSL converge
    clone: `ansible.cfg` has `host_key_checking = True`) and on `dev-operator`. Then `cat /etc/machine-id` over SSH
    must equal step 1's. Remove the `192.168.0.N` line when the Home row is released. *Undo:* `ssh-keygen -R
    192.168.3.N` in the same places.
11. **Checks, in the guest.** Every one must pass, or undo (step 12).
    - `ip -br addr` shows `192.168.3.N/24` and no `192.168.0.N`; `ip route` has `default via 192.168.3.1`.
    - `getent hosts git.chifor.me` → `192.168.2.51`. Runners read it from `/etc/hosts` (`lan_direct_dns`); one that still
      says `192.168.0.51` was last converged before the VIP moved (2026-12-30): converge it from the present `main` and
      check again, no undo for that. Dev workers and reviewers ask the `edge_lan_resolver` drop-in, which still names
      `192.168.0.1`: if that does not answer from `Lab`, point the drop-in at `192.168.3.1` (`resolvectl status` shows
      the server in use).
    - The forge over HTTPS, through the edge's LAN tier: `curl -sS https://git.chifor.me/api/healthz` answers Gitea's
      JSON (`"status": "pass"`), not the edge's 403 page.
    - The registry: `getent hosts registry.chifor.me` → `192.168.0.36`, and
      `curl -sS -o /dev/null -w '%{http_code}\n' https://registry.chifor.me/v2/` → `200`, as `check-ci-runners.py` expects.
    - OpenBao (dev workers and reviewers): `curl -sS https://openbao.lan.chifor.me:30820/v1/sys/health` shows
      `"sealed":false` (the name is pinned to `.41`–`.43` in `/etc/hosts`), `systemctl is-active openbao-agent` →
      `active`, and on a dev worker `cred list` works.
    - A runner: `systemctl is-active gitea-act-runner` → `active`, `journalctl -u gitea-act-runner -b` shows it
      declaring to the forge and fetching tasks, and the runner is `online` in Gitea (org `cchifor`, Actions,
      Runners). Then clear `disabled` and watch its first job end green.
    - A reviewer: its next review lands on a PR.
    - A dev worker: `router.chifor.me` and `relay.chifor.me` answer through the edge (not its 403 page), and SSH from
      the workstation and `dev-operator` works.
    - The tofu record: `tofu -chdir=kubernetes/infra/<module> plan -target='<address>'` from the state copy shows
      `No changes.`
12. **Undo** (a failed check, or a stop at any step from 5 on). The Home address is still free, so the guest can go
    back, the tag again from tofu:
    1. The netplan: while the guest answers on `Lab`, `sudo cp /root/50-cloud-init.yaml.home
       /etc/netplan/50-cloud-init.yaml && sudo netplan generate` (not applied). If it does not answer (or never booted
       on `Lab`), do not guess: with the VM stopped, put that file back on its root volume from the host.
    2. On the host: `qm set <vmid> --ipconfig0 <step 1's value> --name <name>`, `qm cloudinit update <vmid>`.
    3. In the state copy's checkout, the guest's name out of `lab_vlan_guests` (`lab-vlan.tf`; its entry was never
       edited). Land the same edit on `main` by PR straight after, or a later apply from a checkout of `main` re-tags
       the guest. If step 2's PR was never merged, close it: there is nothing to take out.
    4. `qm shutdown <vmid> --timeout 180` (if it runs), then the targeted plan of step 6, read the same way: one
       in-place update, `vlan_id = 3 -> 0` (absent if step 7 never ran) and `started = false -> true`, nothing else.
       Apply it.
    5. The instance-id changes again, so steps 9 and 10 again, with `ip neigh show 192.168.0.N` on the host as the
       MAC check (the host is on `Home`).

    Break-glass, only when no state copy can run tofu: with the guest stopped, `qm set <vmid> --net0 <step 1's net0
    value>` and `qm start <vmid>`, then make the tree say the same (3.) before any other apply of that module, and
    say so in its PR.

### The reviewers (no state)

`kubernetes/infra/reviewers` is declared but in no state (`docs/network-plan.md`, "VMs not managed by OpenTofu"):
tofu owns nothing live there, and a plan from it would create both VMs again. Never run tofu in it. The reviewers'
tag is therefore the one tag set by hand in C1: steps 0–5 and 8–11 as above, and in place of steps 6 and 7, with the
guest stopped, `qm set <vmid> --net0 <step 1's net0 value>,tag=3` (the same `model=MAC`, `bridge=vmbr0` and every
other option, plus `tag=3` only), `qm config <vmid> | grep ^net0` showing the old MAC, then `qm start <vmid>`. In the
undo (step 12), parts 3 and 4 become `qm set <vmid> --net0 <step 1's net0 value>` with the guest stopped, then
`qm start <vmid>`. Step 2's list PR (`kubernetes/infra/reviewers/lab-vlan.tf`) is merged after the reviewer's checks
pass (step 11), as it only keeps the declaration in step with the VM; the undo takes the name out again. Importing
the two VMs into a state is a change of its own.

### dev-worker-4, last

`dev-worker-4` holds the state copy that counts, and steps 5–7 stop it in the middle of its own apply: it cannot apply
its own tag. On `Lab` its tofu has no path to the hosts either ("Where tofu runs", above). So it moves after every
other guest of both modules (and after cloudlab's runners), and after the dated state handover to `dev-operator`
("Which copy counts": `dev-worker-4`'s copy renamed `terraform.tfstate.moved-to-dev-operator-<date>`, the note beside
it). Its steps 2, 6, 7, 11 and 12 then run from `dev-operator`, which stays on `Home`.

### Cloud runners (cloudlab)

The steps of "Per guest", from cloudlab's tree (`../cloudlab/kubernetes/infra/ci-runners`; its state is on
`dev-worker-4` too, `docs/runbooks/ci-runners.md`), with `<address>` = `proxmox_virtual_environment_vm.runner["<name>"]`,
the guest user `ubuntu`, and cloudlab's recipes for steps 6 and 7: `just ci-runners-plan <name>` saves that
runner's targeted plan (the VM and its guest-agent step) as `kubernetes/infra/ci-runners/<name>.tfplan` and shows it;
read it as step 6 says (`vlan_id = 0 -> 3` and `started = false -> true` only, no `terraform_data` line). Then
`just ci-runners-apply <name>` applies that saved file and nothing else, and refuses if there is none or it is stale
(as `just dev-workers-apply` does: "State and known plan lines", above). cloudlab's
module also sets `reboot_after_update = false`. What differs:

- **The prefix and the netplan.** The cloud runners are on `Home`'s /23 today: cloudlab's `network_prefix` default is
  `23`, so their `ipconfig0` is `ip=192.168.0.N/23,gw=192.168.0.1` and their netplan says `192.168.0.N/23`. Step 3
  changes the address and the prefix, to `192.168.3.N/24`; step 4 is `ip=192.168.3.N/24,gw=192.168.3.1`. A /23 kept
  on `192.168.3.N` makes `192.168.2.0/24` (`Infra`) look on-link. Before step 5, read both sources a boot can take:
  `qm cloudinit dump <vmid> network` on the host (`192.168.3.N/24`, gateway `192.168.3.1`), and in the guest `grep -rn
  '192\.168\.' /etc/netplan/` (`192.168.3.N/24` and `192.168.3.1` only) and `ls /etc/cloud/cloud.cfg.d/` (with
  `99-disable-network-config.cfg` the netplan file boots; without it cloud-init renders `ipconfig0` at the new
  instance-id). Neither may still say `192.168.0.N` or `/23`: a runner that boots that way on VLAN 3 is reachable
  only from the console.
- **The drain and the night.** Step 0 is `disabled` in Gitea and the running job ended. The cloud hosts power off at
  night (`scripts/cluster-power.sh`): move a runner in the day, never within half an hour of the nightly power-down.
- **The first tag per host.** cloud1, cloud2 and cloud3 each get `vmbr0v3` and the bond's `bond0.3` at their first
  tagged start: `cloud-ci-18` makes cloud2's, and the first runner moved on cloud1 and on cloud3 makes theirs. On
  each, read the bridge first as above (`vlan_filtering` → `0`; the C1 spec read it on 2026-12-29), then step 8: `ip
  -br link | grep -E 'vmbr0v3|\.3@'`, and the host's own address unchanged: since C3 (2026-12-31), `ip -br addr
  show vmbr0` shows no IPv4 address and `ip -br addr show vmbr0v2` shows `192.168.2.20/24`, `.21/24` or `.22/24`
  (before C3, `vmbr0` held `192.168.0.2N/23`). After a later `just network <host> <primary> <mac>` (cloudlab's
  `converge-network.sh`) on a host with tagged guests, check that `vmbr0v3` is still there.
- **The MAC check and the keys.** Steps 9 and 10 as above, on the cloud host (`tap<vmid>i0`) and the UniFi client list,
  then re-pin `192.168.3.N` on the workstation and in the WSL converge clone, from which ailab's `just cloud-runners`
  configures the pool. Remove the `192.168.0.N` line when the Home row is released.
- **Registration and config.** A built runner keeps its Gitea registration across the move. Its `cloud_gitea_runners`
  row in `inventory/hosts.yml` and its address in the `ci-runner-cloud` Endpoints
  (`kubernetes/apps/infrastructure/monitoring/ci-runners-cloud.yaml`) follow in their own change, as for the ailab
  guests; until then `just cloud-runners -l <name> -e ansible_host=192.168.3.N`.
- **The undo.** Step 12 in cloudlab's tree: the netplan and `ipconfig0` back to `ip=192.168.0.N/23,gw=192.168.0.1`
  (the /23), the runner's name out of cloudlab's `lab_vlan_guests` (`kubernetes/infra/ci-runners/lab-vlan.tf`; its
  entry was never edited), the runner stopped, then `just ci-runners-plan <name>` (`vlan_id = 3 -> 0`, `started = false ->
  true`, nothing else) and `just ci-runners-apply <name>`, then the MAC check with `ip neigh show 192.168.0.N` on the
  host, and the keys again.

### cloud-ci-18 first (the controller test)

`cloud-ci-18` (vmid 6118, cloud2) was created stopped on 2026-12-26 and has never booted: no netplan, no host key and
no Gitea registration yet, so its first boot is on `Lab`. It proves DNS, the forge, the registry and runner
registration from VLAN 3 before anything else moves. Before it: "Before the first guest" for cloud2 (core 1 carries
`Lab` tagged, the edge admits `Lab`), and the memory gate, met on
2026-12-27 (`docs/network-plan.md`, rows `.44` and `.50`): on cloud2, neither `qm pending 6110` nor `qm pending
6111` lists a `new memory` line.

1. **Record.** On cloud2: `qm status 6118` → `stopped`, and `qm config 6118 | grep -E
   '^(name|net0|ipconfig0|agent|onboot):'`: expect `ipconfig0: ip=192.168.0.56/23,gw=192.168.0.1` (the create
   values), `agent: 1` or `agent: enabled=1` (`guest-agent.tf` set it at create, with the VM stopped), and `onboot: 0`.
   From the state's checkout: `tofu state list | grep cloud-ci-18` lists the VM and
   `terraform_data.enable_guest_agent["cloud-ci-18"]`. If one is missing, stop: its create did not finish.
2. **ipconfig0, before any start** (the hand step): `qm set 6118 --ipconfig0 ip=192.168.3.56/24,gw=192.168.3.1 --name
   cloud-ci-18`, then `qm cloudinit update 6118`. `qm cloudinit dump 6118 network` shows `192.168.3.56/24` and gateway
   `192.168.3.1`, and nothing on `192.168.0`. There is no netplan to edit: cloud-init writes it from this at the first
   boot. *Undo:* `qm set 6118 --ipconfig0 ip=192.168.0.56/23,gw=192.168.0.1 --name cloud-ci-18`, then
   `qm cloudinit update 6118`.
3. **The saved plan, still stopped.** From the state's checkout, at a cloudlab `main` where cloud-ci-18's list PR
   (cloudlab #78) was merged after step 2. That PR adds `"cloud-ci-18"` to `lab_vlan_guests`
   (`kubernetes/infra/ci-runners/lab-vlan.tf`), and puts `lab_only = true` in place of `started = false` on its entry.
   `lab_only` means the runner may boot only while it is in `lab_vlan_guests`. The module's `started` and `on_boot` are
   `started && (!lab_only || listed)` (`main.tf`). So a plan with the list empty or left out keeps cloud-ci-18 down: it
   never boots on `Home`, where its `ipconfig0` (step 2) would be wrong. And `started = false` still stops it, listed or
   not, which is its quarantine and step 7's first apply.
   Then `just ci-runners-plan cloud-ci-18`. Read it as step 6 of "Per guest": `Plan: 0 to
   add, 1 to change, 0 to destroy.`, `proxmox_virtual_environment_vm.runner["cloud-ci-18"]` updated in-place, and
   inside it only `network_device` `vlan_id = 0 -> 3`, `started = false -> true` and `on_boot = false -> true`; no
   `terraform_data` line, nothing else. Any other line: do not apply. *Undo:* delete
   `kubernetes/infra/ci-runners/cloud-ci-18.tfplan`.
4. **The apply is its first boot.** `just ci-runners-apply cloud-ci-18` applies that saved plan only: it writes `tag=3`
   into the stopped VM's `net0`, then starts it, on `Lab`, with step 2's `ipconfig0`. Never `qm start` by hand. Then
   the apply waits. The VM has `agent: 1` (step 1) and no guest agent until the converge (step 6), and after the start
   bpg (0.114, cloudlab's lock) reads the VM back by polling the agent for its addresses, for the agent `timeout`,
   which the module leaves at bpg's default `15m`. So the apply sits about 15 minutes after the start, then ends with
   the warning `error waiting for network interfaces from QEMU agent` and no error: the tag and the start are done and
   the state is written. Do not interrupt it. If it is interrupted anyway, or fails, do not run it again: plan again
   (`just ci-runners-plan cloud-ci-18`) and read it before any retry. It shows what is left: `No changes.`, or only a
   part of step 3's lines (`started = false -> true` and `on_boot = false -> true` if the start did not happen);
   any other line, do not apply. Never apply the old plan file again. Until step 6 has installed the agent, a
   whole-module plan or a plan of cloud-ci-18 waits the same 15 minutes on it. After the apply: `qm config 6118 |
   grep ^net0` shows step 1's MAC and `tag=3`, and `qm status 6118` → `running`. It is cloud2's first tagged guest:
   step 8 of "Per guest" on cloud2 (`vmbr0v3`, `bond0.3`, the host's address unchanged: `192.168.0.21/23` on `vmbr0` then, `192.168.2.21/24` on `vmbr0v2` since 2026-12-31). *Undo:* step 7.
5. **Checks.** The MAC check (step 9: `bridge fdb show dev tap6118i0 | grep -i <MAC>` on cloud2, and the UniFi client
   list shows `192.168.3.56` with that MAC). Then pin the key, a first one with no stale line:
   `ssh-keyscan -t ed25519 192.168.3.56 >> ~/.ssh/known_hosts` on the workstation and in the WSL converge clone. In
   the guest (`ssh ubuntu@192.168.3.56`):
   - `ip -br addr` → `192.168.3.56/24`; `ip route` → `default via 192.168.3.1`;
   - DNS: `resolvectl query github.com` answers (the public resolvers, through `Lab`'s Internet), and
     `dig +short git.chifor.me @192.168.3.1` ends in `192.168.2.51` (the gateway's `edge-vip.lan` record answers on
     `Lab`: the spec's open DNS question);
   - the forge through the edge's LAN tier, before the converge pins `/etc/hosts`:
     `curl -sS --resolve git.chifor.me:443:192.168.2.51 https://git.chifor.me/api/healthz` → Gitea's `"status":
     "pass"`, not the edge's 403 page;
   - the registry: `curl -sS -o /dev/null -w '%{http_code}\n' https://registry.chifor.me/v2/` → `200` (its public A
     record is `192.168.0.36`).
6. **RAM scan and registration**, as for every cloud2 runner (`inventory/hosts.yml`, the cloud-ci-16/17/18 note): the
   in-guest RAM scan (8 x `memtester 1200M`, one full loop, 0 failures). Then one ailab PR uncomments cloud-ci-18's
   inventory entry (prepared at `192.168.3.56`) and adds `192.168.3.56` to the `ci-runner-cloud` Endpoints; then
   `just cloud-runners -l cloud-ci-18`. Passed when it is `online` in Gitea, its first job ends green, and
   `getent hosts git.chifor.me` → `192.168.2.51` from `/etc/hosts` (`lan_direct_dns`). An older `192.168.0.51` there
   means that the checkout of this converge is older than the VIP's move: update it and converge again, no undo.
7. **Undo** (a failed check). It has no `Home` life to go back to, so the way back is two applies: first stop it,
   then untag it.
   1. **Stop first, still tagged on `Lab`.** Put `started = false` on its entry (it keeps `lab_only = true`) in the
      state copy's checkout, and land the same change on cloudlab `main` by PR straight after (as in step 12). Then run
      `just ci-runners-plan cloud-ci-18`. The plan must show only `started = true -> false` and
      `on_boot = true -> false`, with no `vlan_id` line. Apply it with `just ci-runners-apply cloud-ci-18`.
   2. bpg asks PVE for a shutdown. Before step 6 there is no guest agent to take it, so expect the stop when the module's
      900 s shutdown timeout runs out. `qm status 6118` must say `stopped` before you go on. Never untag a running
      cloud-ci-18: a single apply that untags and stops leaves it untagged on `Home` with its `Lab` address for up to
      those 900 s.
   3. **Then, to return it to the `Home` addressing as well, a second apply.** Take its name out of `lab_vlan_guests`
      in the state copy's checkout, and land the same change on cloudlab `main` by PR straight after (as in 7.1). Its
      entry keeps `ip = "192.168.0.56"`, `started = false` and `lab_only = true`, so it stays down. Do step 2's undo,
      then plan and apply again. That plan must show only `vlan_id = 3 -> 0`. Afterwards `qm config 6118` must show
      `net0` with no `tag=`. `.56` stays reserved for it on `Home` until then.
   4. **Booting it on `Home` ever again** comes only after 7.3, in this order:
      1. 7.3 is applied: its name is out of `lab_vlan_guests`, and `net0` has no tag.
      2. Step 2's undo is done, and `qm cloudinit dump 6118 network` shows `192.168.0.56/23` via `192.168.0.1`.
      3. Then one PR drops both `lab_only = true` and `started = false` from its entry.
      Never drop `lab_only` and `started = false` while either the tag or the `ipconfig0` is still the `Lab` one: the
      next plan would start it with one side on `Lab` and the other on `Home`.

## Pre-flight gate (clear BEFORE `tofu apply`)

**On-demand heavyweight LLMs (the prerequisite for the 2nd worker per node).** The 2nd worker per
host fits only because the rarely-used heavyweight models on node2/node3 (gpt-oss ~59 GiB, Qwen3.5-122B
~71 GiB GTT) are now **idle-unloaded via llama-swap** rather than pinned resident — see
`docs/runbooks/ai-model-swap.md`. With the model idle, the host drops to ~45% used and ballooning
actually works, so a worker inflates toward the ceiling on demand. Dev-worker memory defaults to a
**16 GiB ceiling with a 4 GiB floor** (module scalars
`dev_worker_memory_mib` / `dev_worker_memory_floating_mib`; per-worker overrides on dw1/dw3 floors
and the dw4 floor, node2) — low floor by design, because ballooning
now inflates busy workers and 4 GiB is what lets a node hold its on-demand heavyweight **plus** its
two workers-at-floor at once.

(Addresses come from `docs/network-plan.md`, the IPAM registry. `.37`/`.38`/`.39` and `.5`/`.6`/`.7`,
the original dev-worker addresses, now belong to cloudlab guests; there is no free static address.)

## Post-testpool ceiling downsize (POC on dev-worker-6, 2026-09-01 — closed 2026-09-21)

> **Closed with dev-worker-6's retirement.** The POC host idled at ~3.7 GiB RSS for its whole run
> (7-day CPU 1.7 %), so the 12 GiB ceiling was never exercised and proves nothing about a busy
> worker. The fleet-wide reduction below is decided from the survivors' measured working sets
> (`node_memory_MemTotal - MemAvailable`, weekly max per worker), not from this POC. The
> `memory_mib` override stays in the module for that change.

Since the test-env pool went live (`kubernetes/apps/infrastructure/testpool/`, `tep`), the heavy
compose stacks (L/XL/Playwright class) lease kata envs on talos-env-node-1 instead of running on
the worker; only S-class (plain pytest, 2–4 GiB) and the small M-class docker tiers stay local, so
the 16 GiB ceiling is oversized. Measured over the 10 days ending 2026-09-01 (node_exporter,
pre-pool load included): peak used was 7.9 GiB (dw4) / 6.9 GiB (dw1), and ≤2.5 GiB on the other
four.

**POC (historical):** dev-worker-6 ran a **12 GiB ceiling** (`memory_mib = 12288` override in
`kubernetes/infra/dev-workers/variables.tf`), hand-applied 2026-09-01 (`qm set 4206 --memory 12288`
+ `qm reboot 4206`) and codified the same day — the first `tofu apply` after the merge no-op'd.
Post-resize checks passed: prometheus-node-exporter :9100 up, local `docker run` fine, `tep list`
reaches the pool. **Fleet-wide plan** (after the POC soaks): drop the ceiling scalar to 12288 for
all workers, freeing 4 GiB × 2 workers of worst-case commitment per node — headroom that feeds the
planned env-big (24 GiB) testpool node. On dw1/dw4 a 12 GiB ceiling meets their codified 12 GiB
floor (floor == ceiling: effectively fixed memory), which matches how node1 already behaves —
ballooning never inflates guests there. Do NOT lower the dw1/dw4 floors as part of this; that
mitigation stands until node1 capacity is fixed (see the note in variables.tf).

Per-node RAM budget (~125 GiB usable): Talos CP (**cp1 24 / cp2 24 / cp3 28 GiB hard** —
`kubernetes/infra/variables.tf`) + ai-llm LXC (96 GiB cap; **~0 GiB when idle-unloaded**, ~59/71 GiB
when a heavyweight is loaded on demand) + runner (24 GiB ceiling / **10 GiB floor**, ×2 node1/node2,
×1 node3) + dev-worker (16 GiB ceiling / **4 GiB floor** — **12 GiB on dw1/dw3**, 6 GiB on dw4,
×2 per node; node1's two raised floors add 16 GiB of guaranteed allocation there). In steady
state (heavyweight unloaded) node3 sits ~45% used and its workers balloon freely toward the
ceiling. **node2 did not have that headroom** while `talos-env-node-1` (16 GiB fixed, the test-env
pool node, retired 2026-10-10 with ADR 0037) ran there: from 2026-09-01 it sat ~93% used,
above PVE's ~80% auto-balloon threshold, so node2's workers were effectively floor-pinned. After
the retirement node2 measured ~79-80% used (2026-10-10: the VM had only ~4 GiB of touched pages to
give back), i.e. at the threshold rather than clearly below it, so dw4's 6 GiB floor stays until node2
is re-measured under load. That floor-pinned the node2 worker (dw5 then, dw4 since the 2026-09-23 re-slot — vmid 4205) into swap-death during a working session the same day (the dw1 2026-08-11
signature: swap full, huge major-fault rate, SSH banner timeouts while ping answers); it now
carries a codified 6 GiB floor (`memory_floating_mib = 6144`). Recovery that worked, twice now:
raise the floor (`qm set <vmid> --balloon <MiB>`) so pvestatd cannot re-pin, then force-inflate
via `qm monitor <vmid>` → `balloon <MiB>` — `qm set` alone never inflates a running guest. **Time-share rule:** a
node serves *either* its on-demand heavyweight *or* its two workers at full tilt — not both. Loading
the 122B on node3 (71 GiB) fits alongside cp3 28 + runner 10 + 2×dev-worker-at-floor 4 = 117 < 125,
with the co-located workers pinned near their 4 GiB floor for that session. If a host shows sustained
`node_pressure_memory`, prefer unloading its heavyweight (or shortening its llama-swap TTL) over
starving a worker.

**Balloon shares (2026-10-02, set outside tofu).** All four workers carry `shares: 3000` (`qm set
<vmid> --shares 3000`); runners keep the default 1000. When pvestatd grows guests it serves the ones
under memory pressure first (guest free memory <= 25% of the floor) and splits the rest of its goal by
`shares` (`PVE::AutoBalloon::compute_alg1`), so an interactive worker gets 3x a runner's slice of
the headroom. Nothing restarts: `shares` is a fast-plug option. bpg/proxmox has **no** attribute for
it (`memory.shared` is the PVE `shared` setting, a different thing) and never sends it, so `tofu apply`
leaves it alone, but a recreated VM comes back at the default. Reapply it after any rebuild. Context:
`plans/2026-10-02-balloon-headroom-plan.md`.

## Provision

```bash
# 1. tofu — create the 4 VMs (separate state from runners/Talos)
cp kubernetes/infra/dev-workers/terraform.tfvars.example kubernetes/infra/dev-workers/terraform.tfvars
#   fill pve_api_token + dev_worker_ssh_public_key (reuse the runners' values)
just dev-workers-plan      # whole module, saves nothing: expect 1 download_file + 4 VMs (scsi0 60G import + scsi1 128G blank; dw2's 225G)
just dev-workers-plan dev-worker-1    # one VM: saves kubernetes/infra/dev-workers/dev-worker-1.tfplan and shows it
just dev-workers-apply dev-worker-1   # applies only that saved plan; then the next VM, the same two steps

# 2. reach the guests (c4 is created by cloud-init on first boot)
just ping-dev-workers      # or: ssh c4@192.168.3.8

# 3. ansible — configure (Claude Code + Codex + docker + tmux + ttyd/Caddy + dashboard …)
just dev-workers
just dev-workers           # run twice — the 2nd run should report near-zero changed (idempotency)
```

## One-time manual steps (per worker)

Auth is **subscription OAuth** — provisioning injects no keys, and these three logins stay manual
**by design**: they are interactive browser flows against personal accounts, not distributable
secrets, so there is nothing a vault could hold on their behalf. The credentials that *are*
distributable (the Gitea forge PAT, and anything added later) move out of Ansible and into OpenBao
once `dev_worker_enable_openbao` is on — see § "Credentials via OpenBao (ADR 0020)" below.

By default **everything runs as `c4`**
(the SSH console, the ttyd web UI, the dashboard, and any agent jobs are all the one `c4` identity),
so you log in **once as `c4`** and both the console and the web UI are authenticated:

```bash
ssh c4@192.168.3.8           # (.9/.10/.11) — the ttyd web UI is the SAME c4 session
claude                       # Claude (Max/Pro) OAuth login  → ~/.claude
codex login                  # Codex (ChatGPT) login         → ~/.codex
gh auth login                # for the dashboard 'github' window (gh-dash)
```

No second account, no ACL re-run. `c4` owns its own token store, so **tokens refresh cleanly** during
normal use. The web UI (ttyd) and SSH attach the same tmux `main` session, so a `claude`/`codex` task
started in one continues seamlessly in the other.

Verify:
```bash
ssh c4@192.168.3.8 'claude --version && codex --version'   # both resolve from ~/.npm-global/bin
```

**Codex version + model are ansible-managed** (role `dev_worker`, `tasks/codex.yml`, tag `codex`):
`dev_worker_codex_version` (read from the tool manifest's `codex` entry, § "Tool manifest", which is where a
bump goes) is a floor — an older CLI is upgraded to exactly it, a newer one is left
alone (the CLI the role installs does not self-update; only the app-server daemon's package does, see
"Codex upgrades and the app-server daemon". New models are gated on the CLI version upstream:
`gpt-6.3-astra` is refused from 0.172.0 and served from 0.177.4, measured 2026-12-13) —
and `dev_worker_codex_model` / `dev_worker_codex_reasoning_effort` (`gpt-6.3-astra`, the latest Astra, / `xhigh`) are
written as top-level keys into each user's `~/.codex/config.toml` in place and section-aware
(`ini_file` with no section touches only the region above the first `[table]`, so the
`[projects.*]` trust tables codex appends and any `[profiles.*]` are never edited). Roll out alone with
`ansible-playbook dev-workers.yml -t codex`. A model bump also changes the estate skills
(`files/feature-implementation-skill.md`, `files/review-pr-skill.md` name the model), which deploy under
the `skills` tag, so roll that out with `-t codex,skills`, one host at a time (`--limit dev-worker-N`,
`--check --diff` first). Merging a bump is itself the fleet rollout: the daily converge (below) applies
main's full role to every worker at once the next morning. So merge only once the router serves the
model (and its rollback route `fallback-codex` lists it), and finish the host-by-host converge before
that run. After it, see "Codex upgrades and the
app-server daemon". The reviewer VMs have their own floor, managed separately and not moved with this
one: `reviewer_codex_version` in `reviewers.yml` (its probe/upgrade tasks carry the `reviewbot` tag, so
the documented `-t reviewbot` rollout includes them). Reviewer-2 selects its review models
through `pr_reviewer_llm_models` and the router seat's `models` map in its host_vars.

**Codex's managed sandbox needs a bubblewrap AppArmor profile** (`tasks/codex_sandbox.yml`, tags
`codex` / `codex-sandbox`). Ubuntu 24.04 sets `kernel.apparmor_restrict_unprivileged_userns=1`, so
without it every command in a sandboxed session (anything but `--yolo`) dies before starting with
`bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`; dmesg shows
`apparmor="DENIED" profile="unprivileged_userns" capname="net_admin"`. The role installs the distro
`bubblewrap` (codex prefers a `bwrap` on PATH over its bundled copy) and loads
`/etc/apparmor.d/bwrap-userns` (Ubuntu's own `bwrap-userns-restrict`, renamed): `/usr/bin/bwrap` may
create the namespace, but everything it runs is stacked under `unpriv_bwrap`, which denies every
capability. That way bwrap is not a general way to get a full-capability user namespace. The role
refuses to run if the stock profile is also loaded (two profiles on one path). Check a worker with
`codex sandbox -c sandbox_mode='"workspace-write"' -- sh -c 'touch x && echo ok'` from a scratch dir.

**The Codex sandbox has network** (`[sandbox_workspace_write] network_access = true` in each user's
`~/.codex/config.toml`, set by `tasks/codex.yml` from `dev_worker_codex_sandbox_network`). Without it,
every sandboxed command runs in an empty network namespace, and `git push` fails with
`Could not resolve host: git.chifor.me` although the worker's own DNS is fine. That was the
2026-09-26 dev-worker-4 report, which read as a DNS outage.

**git only reads `~/.git-credentials`** (`tasks/git_credential_helper.yml`). Each user's
`credential.helper` in `~/.gitconfig` is `/usr/local/bin/git-credential-store-readonly`. It answers
`get` from that file only, and ignores `store` and `erase`, because the file already has an owner: the
OpenBao agent. With git's stock `store` helper, a 401 to the credential git had sent deleted the
line. On 2026-10-09 a CNPG operator upgrade restarted infra-pg, and for those
~3.5 minutes Gitea answered 401 to VALID tokens, because it could not look them up in its database.
dev-worker-3 lost its only credential that way, and its agent stopped to ask for a credential refresh
until the OpenBao agent's next periodic render put the line back. Now the credential survives the
outage: requests made during it still fail and are not retried, but the next attempt after Gitea
recovers authenticates. A token that really is revoked keeps getting 401s until the source the file
comes from has the new one: OpenBao (§ Rotation in `openbao-dev-workers.md`). The SOPS path
(`dev_worker_gitea_token`) is gone: without `dev_worker_enable_openbao` the role now stops in
`tasks/git_forge.yml`.

The task stops, naming the value, rather than overwrite a helper it did not set: anything in
`~/.gitconfig` other than `store`, the read-only path, or nothing (an empty entry included, since it
resets git's helper list); any `credential.helper` in `~/.config/git/config` (`git config --global`
reads that file but writes only `~/.gitconfig`); or a config it cannot read or write. Remove the helper
or bring it into the role. The old `unable to get credential storage lock ... Read-only file system`
line inside the Codex sandbox came from `store` rewriting the file after each success, and is gone with
it.

**Commit identity** (`tasks/git_identity.yml`, `-t git-identity`). Each user's `~/.gitconfig` sets
`user.name`/`user.email` to `<slot>-bot <<slot>-bot@noreply.git.chifor.me>`, whichever Gitea login
the slot pushes with (that one moves per slot: `openbao-dev-workers.md` § "Gitea identity cut-over
(per slot)"). Before this, agents set identities per repository when git had none — `Constantin
<chifor@gmail.com>`, `Codex <codex@chifor.me>`, `gitea_admin <gitea@local.domain>` in
`/workspace/c4/*` and `/home/c4/platform` (2026-10-11). The task therefore removes `user.name`/
`user.email` from the repository config and `config.worktree` of every checkout it finds under the
users' homes and `/workspace/<user>` (depth 4, plus registered worktrees), except under
`dev_worker_git_identity_keep_paths`; `--check` only says "would correct". It then reports, without
failing the run or printing values, every checkout whose effective author or committer (`git var`,
as that user) is still not the slot's, every checkout git cannot open, and
`GIT_AUTHOR_*`/`GIT_COMMITTER_*` in profiles, agent units or running processes; other global config
that may matter is listed as capped inventory. A running job keeps its environment until it
restarts.

### Codex through the router (since 2026-10-09)

**All four workers' Codex runs on the estate's LLM router** (router.chifor.me). Until 2026-10-10 it ran on one
router-held ChatGPT subscription, account `codex-5`. Since then it runs on the smart pool `pool-codex`, which spreads
conversations over all five router-held subscriptions (`codex` … `codex-5`). The workers do not use their own ChatGPT
logins for this. Role `dev_worker`, `tasks/codex.yml`, `dev_worker_codex_router_enabled: true` in
`group_vars/dev_workers.yml`. Each user's `~/.codex/config.toml` gets:

```toml
model_provider = "llm-router"            # top level, next to the model pin

[model_providers.llm-router]
name = "llm-router"
base_url = "https://router.chifor.me/v1"
wire_api = "responses"
auth = { command = "/usr/local/bin/codex-router-key" }
```

The escape hatch to the host's own ChatGPT login is the profile file `~/.codex/chatgpt.config.toml`
(`model_provider = "openai"`), used as `codex -p chatgpt`. Codex 0.162 refuses `-p chatgpt` while
`config.toml` still holds the legacy `[profiles.chatgpt]` table ("move those settings into
~/.codex/chatgpt.config.toml"), so the role removes that table.

How a request travels:

1. Codex runs `/usr/local/bin/codex-router-key` for its bearer. The helper reads this host's router
   key with `cred get <hostname> llm_router_codex_key` (OpenBao `af/dev-workers/<hostname>`). It
   keeps the last good value in `~/.config/llm-router/codex.key` (0600) and prints that copy when
   the vault cannot be read. It says so on stderr: `... failed; using the cached key`.
   `CODEX_ROUTER_NO_CACHE=1` skips the fallback, which is how the fleet validator proves the live
   vault path. The key is never in the config file, and never in the environment of
   the CLI or its tools.
2. Codex sends its own Responses request (the real model name, `gpt-6.3-astra`) to
   `https://router.chifor.me/v1/responses`.
3. **Per-key routing** (since 2026-10-09, llm-router model mode, `docs/runbooks/llm-router.md`
   § "Per-key routing release").
   - Each worker's key is limited to its own pointer route `dw-N`, which is also the key's
     `defaultRoute`.
   - The CLI's model name is not a route, so the router serves it in **model mode** on `dw-N`.
     Today every `dw-N` points to the smart pool `pool-codex`: every Codex subscription, any-model
     (`*`) targets, conversation placement and `native: ["codex-responses"]`, so the request is
     passed through as sent.
   - **Which models a worker may ask for.** `pool-codex` carries an allowlist (the pool setting
     `allow`): the six models the old `dw-gpt-*` routes served (`gpt-6-astra`, `gpt-6-sol`,
     `gpt-6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra` and `gpt-5.6-luna`), plus `gpt-6.3-astra`, the
     workers' default model since 2026-12-13. The default moves only once the router serves the new
     model: the role change is merged after the router change.
     The rollback route `fallback-codex` carries its own `models` list, and it must include the workers'
     default model too. Otherwise a rollback to it answers `400 MODEL_NOT_SUPPORTED` to every default
     `codex exec`.
     A new model also has to be in each Codex account's models. The router refreshes those from
     upstream's catalog every 30 minutes, replacing any hand edit, and upstream lists a version-gated
     model only to a client version it serves. So enabling a newer model is an llm-router change, not a
     config edit (`docs/runbooks/llm-router.md`). Codex also takes the model's metadata from the router's
     Codex-native catalog (`~/.codex/models_cache.json`, fetched for the CLI's client version even with
     `api_key_model_discovery = false`). A model missing from it runs on fallback metadata, and every
     run warns "Model metadata for `<model>` not found".
     - Any other model name gets `400 MODEL_NOT_SUPPORTED` before any upstream call, as before.
     - Even without the allowlist, the accounts' catalogs would bound it.
     - The allowlist keeps the per-key model set explicit if a catalog grows.
   - **To move one worker** to another subscription or a pool, repoint its `dw-N` (one config
     change, `PUT /admin/v1/config`, or the chat's `/point dw-N`). Nothing changes on the worker.
     Put the same `models` allowlist on the new target route.
   - The response header `x-router-route` and the journal (`route: dw-N`) show where each request
     went.

The router's console (Activity, API keys) shows each worker's requests under its own key:
`dev-worker-N codex per-key (ailab dev worker, <ip>)`.

| host | router key | prefix | route (default) |
|---|---|---|---|
| dev-worker-1 | `key_056782fff988` | `lrk_zjqj` | `dw-1` |
| dev-worker-2 | `key_f68566fbf013` | `lrk_zhVO` | `dw-2` |
| dev-worker-3 | `key_23f0823b6934` | `lrk_C3bB` | `dw-3` |
| dev-worker-4 | `key_dc874b9d0a75` | `lrk_UNcf` | `dw-4` |
| dev-worker-5 | `key_f68810a256f5` | `lrk_Kcw6` | `dw-5` |
| dev-worker-6 | `key_ce5256c63024` | `lrk_dDUG` | `dw-6` |
| dev-operator (not a slot) | `key_ba5dcb3ab9e6` | `lrk_Gc9y` | `pool-codex` (dw-6's routes with its pointer's target; "The operator VM") |

**Routing.** Each key is limited to its pointer `dw-N`, which points at the smart pool `pool-codex` (every Codex
subscription, Codex-native, conversation placement). To roll the workers back, repoint `dw-N` → `fallback-codex`.
It is a plain `usage` route over all five Codex accounts (`*` targets, Codex-native, conversation placement) and does
not need the `smart-pools` plugin. See `llm-router.md` § "Codex fallback route (2026-10-11)".
The dev-operator key names `pool-codex` itself, not a pointer, so repointing `dw-N` does not move that VM: to follow a
rollback, `PATCH /admin/v1/keys/key_ba5dcb3ab9e6` with `routes: ["fallback-codex", "qwen-27b", "pool-claude"]` and
`defaultRoute: "fallback-codex"`, and back again afterwards. Its key expires on **2027-12-29**; replace it by
2027-12-15 ([openbao-dev-workers.md, "The router key"](openbao-dev-workers.md#the-operator-vm-dev-operator)).

**Change what a worker's key can reach.** Ask the router's Assistant ("add pool-claude-api to dev-worker-1's key") and
apply its card, or use Edit routes on the console's API keys page. `PATCH /admin/v1/keys/<id>` with the whole `routes`
list is the API form. All three change the same key in place: its token, id and expiry stay, the next request uses the
new routes, and nothing changes on the worker. Do not rotate a key for this.

Besides `dw-N` and `qwen-27b`, all four keys hold `pool-claude-api`: dev-worker-1 since 2026-11-06 (with that `PATCH`),
dev-workers 2 to 4 since 2026-11-07 (through the Assistant). A worker reaches it by asking for the model `pool-claude-api`;
its Codex default stays on `dw-N`. That pool is Anthropic API accounts, and keys have no spend limit, so grant it deliberately.

**Previous keys, revoked on 2026-10-11.** These keys and the six `dw-gpt-*` routes they were limited to are gone (see
`llm-router.md` § "Claude tools and route cleanup (2026-10-11)"). They were:
- `key_aa2543746716` (`lrk_w7bR`)
- `key_43132b508eaa` (`lrk_UxUf`)
- `key_65e07ec0f75a` (`lrk_meXV`)
- `key_b06fc4e10a3c` (`lrk__1Wv`)

The old keys' values are in the git history of
`kubernetes/apps/infrastructure/security/openbao/devworker-seeds.sops.yaml`; this runbook only
lists IDs and prefixes.

When the soak ends, revoke them in the router: `DELETE /admin/v1/keys/<id>`, or the console's API
keys page. Dropping them from the seed file does not do it: they stay valid until 2027-10-09.

All keys expire on **2027-10-09** (365 days). The current values live only in
`kubernetes/apps/infrastructure/security/openbao/devworker-seeds.sops.yaml`
(`dev-worker-N.json` → `af/dev-workers/dev-worker-N`, seed-wins). From there the
`openbao-devworker-provision` Job writes them to the vault.

**Shared quota and capacity.** The four workers share the five Codex subscriptions of `pool-codex`.
- The pool places each conversation on the account with the most included quota left per day until its reset. It
  weights that by the account's current load and uses credits only when no account has quota left.
- `GET /admin/v1/pools` shows each member's tier, score and the reason it is excluded; the Status page shows each
  account's windows.
- Each account's `concurrency` caps its requests in flight: `codex` 1, `codex-2`, `-3` and `-4` 4 each, `codex-5` 16.
  - These are the live values, checked against `GET /admin/v1/config` on 2026-10-11.
  - codex-5 was raised from the 6 documented earlier, and codex-2..4 from 1, with the owner's OK during the
    smart-pools work on 2026-10-10. The pool spreads load, so the per-account caps were raised.
  When every member is full, a request gets `429 busy` with `Retry-After`, which Codex retries.
- Run `codex -p chatgpt` to work on the host's own login meanwhile.

**CLI and daemon must agree on features.** Codex TUIs attach to the managed app-server daemon
(`~/.codex/app-server-control/*.sock`), whose updater upgrades it on its own (0.162.0 on 2026-10-09
while the CLI was 0.160.0). A TUI refuses a daemon whose feature set differs from its own:
"Background server has incompatible feature settings ... requires api_key_model_discovery to be
disabled". The role pins `[features] api_key_model_discovery = false`: discovery asks the router's
`/v1/models`, whose OpenAI list codex cannot decode, and its default flipped between 0.160 and 0.162.
At that prompt, **1. Run without daemon this time** is always safe. **2. Restart with these settings**
restarts the daemon and interrupts the TUIs attached to it.

**Retry budget.** The router provider sets `stream_max_retries = 8` and `request_max_retries = 6`
(`dev_worker_codex_router_stream_max_retries` / `_request_max_retries`) so a router restart does not
fail the agent's turn; it is a safety net under the edge hold proxy and the router drain. Codex 0.162.1's
defaults are 5 and 4. Measured on dev-worker-1 against a stub that always answers 502 (request
errors) or cuts the SSE stream after `response.created` (stream errors):

| | defaults (5 / 4) | 8 / 6 |
|---|---|---|
| 502 on every POST | 30 POSTs, about 25 s ("Reconnecting... 5/5") | 57 POSTs, about 164 s ("Reconnecting... 8/8") |
| stream cut every time | 6 POSTs, about 9.5 s | 9 POSTs, about 56 s |

Backoff grows with each attempt, so the router has about a minute to come back for a cut stream and
about two and a half minutes for 502s. The values are written into `~/.codex/config.toml`, but a running
app-server daemon keeps the configuration it started with and TUIs attach to it: the new budget applies
to a worker only after `codex app-server daemon restart` (see below), which interrupts attached TUIs.
Applying the role alone changes nothing for sessions already running.

**After any change to the provider settings,** restart the managed app-server daemon as the user:
`codex app-server daemon restart`, then restart open TUIs. Codex >= 0.158 keeps the provider the
daemon started with. Check for attached TUIs first: a client of the daemon socket is a session whose
work a restart interrupts. As the user:

```bash
s=$(readlink -f ~/.codex/app-server-control/app-server-control.sock)
ss -xp | grep -F "$s" | grep -v LISTEN   # one line per attached client; none = safe to restart
# which TUI it is: the 8th column is the client's socket inode
ss -xp | awk -v i="$(ss -xp | grep -F "$s" | grep -v LISTEN | awk '{print $8}' | head -1)" '$6==i'
```

`scripts/validate-codex-fleet.sh` reports `daemon=<version>` next to `codex=` and marks
`SKEW(cli!=daemon)`. `dev_worker_codex_version` is 0.180.0 (2026-12-29; gpt-6.3-astra's own floor is
0.177.4, 2026-12-13). The `auth` command was measured on 0.160.0.

**Codex upgrades and the app-server daemon.** A CLI upgrade (a `dev_worker_codex_version` bump) does not
reach everything at once:
- `codex exec`, what the cross-validation skills run, starts its own app server. It uses the new CLI and
  the config's `model` from its next run.
- A TUI attaches to the managed app-server daemon unless started with `codex --no-daemon`. The daemon
  runs the session and makes its model requests, so upstream's client-version gate applies to the
  daemon's version: a TUI on `gpt-6.3-astra` needs a daemon on 0.177.4 or later. A running daemon also
  keeps the default model, provider and profile files it started with.
- The role neither restarts the daemon nor manages its package. Codex's own updater, which runs inside a
  live daemon, installs the latest public release about hourly and restarts it with a 60 s grace,
  whether TUIs are attached or not. Measured on the workstation 2026-12-13: 0.173.0 → 0.177.4,
  `trigger: scheduled`, in `~/.codex/app-server-daemon/daemon-updater.stderr.log`. That restart is also
  what can re-attach a `--yolo` thread under the config's sandbox. `codex app-server daemon restart`
  re-runs the same package. On 0.177.4 the only manual update is `update --from-cli --yes`, which copies
  and pins the CLI's build.

After the converge, as each user:

```bash
codex app-server daemon version   # status, appServerVersion; an error or "notRunning" = no daemon
```

- **No daemon running** (all four workers on 2026-12-13): nothing to restart, but the installed package
  is old (`readlink ~/.codex/packages/app-server-daemon/current`: 0.167.0 to 0.169.0 on the workers that
  day, below the floor). The next TUI would start it, and minutes later the updater would replace it and
  restart the daemon under that TUI. Only a running daemon updates, so warm it up while nothing is
  attached. First confirm no codex process runs for the user. Then run `codex app-server daemon start`
  and repeat `codex app-server daemon version` until `appServerVersion` is 0.177.4 or later. On the
  workstation the updater's first check came about 5 minutes after start, and it restarted the daemon
  once. Until then, start TUIs with `codex --no-daemon`. `codex app-server daemon update --from-cli
  --yes` is the immediate alternative, but it pins the daemon to this CLI's build.
- **A daemon running with no client attached** (the `ss -xp` check above): `codex app-server daemon
  restart` picks up the new default model if `appServerVersion` is at or above the floor. Below the
  floor, leave it: its updater replaces it within the hour, and with no client the restart interrupts
  nothing.
- **A TUI attached:** leave it. Never restart a daemon under an attached TUI. Restarting only the TUI
  re-attaches it to the same daemon, which keeps its old version and default model. At a safe point, its
  owner closes every TUI attached to that daemon. Then they restart the daemon (above the floor) or warm
  it up (below it), as above, and reopen. `codex --no-daemon` is the immediate alternative.

**Check a worker:** `scripts/validate-codex-fleet.sh dev-worker-3` (or the whole fleet). Router mode
reports `router(llm-router)`: the key helper must yield a key, then a real `codex exec` goes through
the router.

**Rotate a worker's key.**

Only when the token itself must change, for example after a leak. To change what a key can reach, see "Change what a
worker's key can reach".

1. Mint the new key: router admin API `POST /admin/v1/keys` with the old key's `name`, `routes` and
   `defaultRoute` (read them from `GET /admin/v1/keys`) and `expiresInDays`, then read the value once
   with `POST /admin/v1/keys/reveal/<revealId>`. The agent access flow (`/agent/skill.md`) cannot do
   this: an approved request sets no `defaultRoute`, and `dw-N` needs one.
2. Re-encrypt it into `devworker-seeds.sops.yaml` (decrypt, edit, `sops -e --filename-override`,
   every leaf `ENC[`).
3. Merge, then delete Job `openbao-devworker-provision` so Flux re-runs it.
4. The helper picks the new value up on its next call. Once the journal shows the worker on the new
   key, revoke the old one: `DELETE /admin/v1/keys/<id>`. Revoking first would answer 401 until the
   vault has the new value.

**Turn it off** (all workers, or one host in `host_vars`): `dev_worker_codex_router_enabled: false`
→ `ansible-playbook dev-workers.yml -t codex`, then `codex app-server daemon restart` per user. The
provider table, the top-level key and each user's cached key are removed, and Codex is back on
the host's own ChatGPT login. Revoke the keys on the router if they are no longer wanted.

| symptom | cause / fix |
|---|---|
| `401 UNAUTHORIZED` from the router | key revoked or expired: rotate (above) |
| `codex-router-key: no router key` | vault unreachable and no cached copy yet: `cred list` (sink token, sealed vault), see `openbao-dev-workers.md` |
| `403 ROUTE_NOT_ALLOWED` | the request named a route the key does not allow (each key is limited to `dw-N`): check the worker's `base_url`/model and the key's routes |
| `400 MODEL_NOT_SUPPORTED` | the CLI asked for a model outside `pool-codex`'s allowlist (`allow`): add it with `configure_pool` |
| `400 UNSUPPORTED_PARAMETER: include` | the request reached a route without `native: ["codex-responses"]` (subset parser): check where `dw-N` points |
| `429 ... busy` | every account in `pool-codex` is at its concurrency: wait, or raise an account's `concurrency` |

#### Local models: agents on `qwen-27b` (since 2026-11-01)

Each worker's router key also reaches the estate's local model. It uses no subscription quota.

| name (route) | serves | speed | context | notes |
|---|---|---|---|---|
| `qwen-27b` → route `qwen3.8-27b` | cloud2 and cloud3 (since 2026-11-05), vLLM, Qwen3.8-27B W4A16, the same checkpoint and flags on both | ~116 tok/s output | 262k | the router puts each new conversation on the less busy box and keeps it there (`llm-router.md` § "flash-next retired") |

`flash-next` (route `qwen3.8-flash-next`, cloud3's llama.cpp) was **retired on 2026-11-05** by the owner: its
profile, its pointer and its place on the worker keys are gone, and `local-agent flash-next` says so. Use
`-p qwen-27b`.

**How a request gets there.**
- `qwen-27b` is a router pointer, and the worker's key allows it besides its `dw-N`.
- A request that names it is route mode on that pointer, while Codex's default model still takes `dw-N` → `pool-codex`.
- The targets are chat-backed (OpenAI-compatible servers), so the router brings the Codex CLI's own Responses
  request into its Responses subset. It drops what a chat server cannot use: `prompt_cache_key`, `client_metadata`,
  reasoning summaries, the `web_search` and multi-agent tool groups. It also drops `reasoning_effort`, as a
  disclosed lenient-route control. The response carries `x-router-adapted: codex-responses` (llm-router#127,
  `docs/runbooks/llm-router.md` § "Local follow-ups release").
- **The profile turns Codex's apps off** (`[features] apps = false`). The ChatGPT login's apps connectors
  (`mcp__codex_apps__*`) add about 129 tools on codex 0.167, so a direct `codex -p qwen-27b` sent 146 tools and the
  router refused it at its 128-tool cap: `tools must be a bounded array` (found 2026-12-08). The old
  `local-agent` was never affected, because its private `CODEX_HOME` held no apps. The profile is its own file
  (`~/.codex/qwen-27b.config.toml`), so its `[features]` table applies only under `-p qwen-27b`. Plain `codex` keeps
  its apps, as checked with `codex features list` while the profile was present.

**`local-agent qwen-27b [-r] [-C <dir>] "<brief>"`** (`/usr/local/bin/local-agent`) is how either CLI starts an agent on a
local model. `qwen-27b` is the only model it accepts (`flash-next` gets a retirement notice, anything else exit 2).
Since 2026-12-09 (PR #2233, phase 2 of `plans/2026-12-08-dev-worker-qwen-pi-recipe-plan.md`) it is a
shim over the recipe `run-qwen-agent.sh` (repo: `scripts/qwen-subagent/`, installed at `/opt/qwen-pi/recipe/`). The
old shim, which ran `codex exec` on the model's profile, is kept as `files/local-agent-codex` for reference only.
The shim reads `/etc/qwen-agent.env`, written by the role, and has no override for it, so a caller cannot loosen the
settings. The recipe takes a slot, probes the router (do not probe first), runs the harness with two deadlines and
prints the agent's final answer.
- **`-r`:** read-only (Pi gets only `read,grep,find,ls`; codex gets `-s read-only`). One case cannot be enforced:
  the `codex` harness inside a sandboxed Codex session, where a nested Codex sandbox cannot start and the parent's
  sandbox is not read-only. That case exits 14 ("read-only cannot be enforced by a nested Codex sandbox") and fails
  closed: the managed `~/.codex/AGENTS.md` block and the Claude skill tell the caller never to drop `-r` to get past
  it, but to do the read-only task itself and say that the local model did not do it. With the `pi` harness (the
  default), `-r` works inside Codex too.
- **Harness:** `dev_worker_qwen_agent_harness` is `pi` (the fleet default since 2026-12-09, PR #2244, after the
  phase-5 gate; results in the plan's "Record" section) or `codex` (the recipe's own codex mode, the rollback).
- **Pi runtime:** Pi 1.8.0 (`@earendil-works/pi-coding-agent`) on its own Node 22 (22.23.5), in
  `/opt/qwen-pi/releases/<pi>-node<node>/`, with `/opt/qwen-pi/current` pointing at the active release. The newest
  previous release is kept so that a run in flight survives an upgrade. The system node, npm and PATH are untouched:
  Claude and Codex still use `/usr/bin/node` v20.
- **Deadlines:** 60 minutes in total and 15 without progress. Progress is a file created or modified in the
  worktree (not `.git`, `node_modules`, `target`, `dist`, `build`, `.venv`, `__pycache__`), growth of Pi's session
  files, or, on the codex harness, growth of `transcript.log`. The recipe also cuts a run with no worktree change
  for twice the no-progress time (`QWEN_NOFILE_S`). Under `-r` both progress cuts are off (a read-only agent
  writes nothing); only the 60-minute total deadline applies. The total deadline starts once a slot is taken.
- **Slots:** at most 2 runs at once per user. A third prints a waiting line on stderr, waits up to 120 s, then
  exits 15 (busy).
- **Confinement:** `QWEN_CONFINE=required`. Pi has no sandbox of its own and runs under bwrap (filesystem
  read-only, writable only in the worktree and the agent's own run directories). Inside a sandboxed Codex parent, that sandbox applies
  instead. The outcome line says which one: `confine=bwrap|parent|codex|none`. A bwrap that cannot start gives exit
  14, never an unconfined run.
- **The router key** is readable by the agent, as before. Put no secrets in the brief.

| exit | meaning |
|---|---|
| 0 | ok |
| 2 | usage (also a nested call: an agent on the local model cannot start another) |
| 10 | router unavailable |
| 11 | no progress |
| 12 | total deadline |
| 13 | agent or harness failed |
| 14 | misconfigured: wrong key or route, no confinement, an unusable state dir, or `-r` that cannot be enforced (see `-r`) |
| 15 | busy: no slot within the wait |
| 130 | interrupted |

The rule for callers: on 10, 11, 12, 13 or 15, do the task yourself and say that the local model did not do it. On
14, stop and report; do not work around it. In the `-r` case above, never drop `-r`: do the read-only task yourself
and say that the local model did not do it.

**Output.** stdout is the agent's final answer. stderr carries one `outcome=... exit=... confine=...` line from the
recipe and one `local-agent: model ..., harness ..., exit N, outcome ...` line from the shim. Run evidence is in
`/tmp/qwen-agent-<uid>/runs/<id>/`: `transcript.log`, `answer.txt`, `session/`. The shim deletes run
directories older than 3 days at the start of the next run, and `/tmp` is cleared at boot.

**State dir.** Runs and the slot locks share one per-user directory, `/tmp/qwen-agent-<uid>/` (mode 0700; PR #2241).
- It is the one place both a plain shell and a Codex `workspace-write` sandbox can write. That sandbox makes
  `~/.local/state` and `/run/user` read-only; until #2241 the shim kept its state in `~/.local/state`, and every
  call from a Codex tool call exited 1.
- Every caller shares the slots, sandboxed or not; there is no override. A caller's `XDG_STATE_HOME` or
  `QWEN_SLOT_DIR` is ignored. A state dir that is a symlink or not the user's is refused with 14.
- `/etc/tmpfiles.d/qwen-agent.conf` (`x /tmp/qwen-agent-*`) keeps it out of the role's 8h `/tmp` aging
  (`tasks/tmp_hygiene.yml`), so the 3-day prune applies and a slot lock is never aged away.
- Older runs may still sit in `~/.local/state/qwen-agent/`, unused.

**Settings and rollback.**
- Settings are the `dev_worker_qwen_agent_*` and `dev_worker_qwen_pi_*` / `dev_worker_qwen_node_*` variables in
  `ansible/roles/dev_worker/defaults/main.yml`: `harness`, `slots` (2), `confine` (`required`), `slot_wait_s` (120),
  `total_deadline_s` (3600), `noprogress_s` (900), `recipe_dir`. The role writes them to `/etc/qwen-agent.env`.
- Flip one worker: set `dev_worker_qwen_agent_harness` in its host_vars and converge with `-t qwen-agent`.
  `-e dev_worker_qwen_agent_harness=codex` works for a one-off, but the 06:35 daily converge reverts it, so a durable
  change goes in host_vars.
- Roll back to the old behaviour: harness `codex`, with the deadlines kept. Converge with the whole `-t qwen-agent`
  tag from a checkout that includes #2240, never a narrower task selection: the tag also deploys the recipe, the Claude
  skill and the Codex `AGENTS.md` block, so the fail-closed `-r` rule lands in the same converge as the `codex`
  harness (the older "run without `-r`" text must never run alongside `codex`). `/opt/qwen-pi` is never deleted by a
  rollback, and turning the local models off removes only the shim, `/etc/qwen-agent.env` and
  `/etc/tmpfiles.d/qwen-agent.conf`.
- The shim has a test, `ansible/roles/dev_worker/tests/test-local-agent.sh` (stub recipe: env, args, exit codes,
  nested-call guard). It runs in the `dev-worker-scripts` CI workflow.

**From Codex.** Ask for an agent on `qwen-27b`. The managed block in `~/.codex/AGENTS.md` tells Codex
to run `local-agent`, because neither of Codex's own ways works:
- **It refuses the model:** codex 0.166 checks its `model` override against the built-in catalog ("Unknown model
  `qwen-27b` for spawn_agent").
- **A plain `codex exec` from inside a Codex session cannot start:** the session's sandbox makes `~/.codex`
  read-only ("failed to initialize in-process app-server client: Read-only file system").
- **A nested sandbox cannot be built either:** "app-server socket directory must be a user-owned directory with mode
  0700".

`local-agent` avoids all three. A `model_catalog_json` file with local entries would make `spawn_agent` accept the
names (tested 2026-11-01), but it freezes the GPT models' metadata on every worker. It is not used.

**By hand, a whole session on a local model:** `codex -p qwen-27b`. The profile file
`~/.codex/<name>.config.toml` sets the model, the context window one session may use and, optionally, Codex's
compaction threshold (`model_auto_compact_token_limit`).
- **qwen-27b** keeps 262,144, the vLLM `max_model_len` of all three boxes, with a compaction limit of 196,608 since
  2026-12-07 (Codex's default 90 %, ~235.9k, left too little room: one turn grew a session from 228,661 to 248,725
  input tokens and it ended `finish: length` with no answer). vLLM gives each sequence up to that length from a
  per-box paged KV pool and preempts rather than fails when the pool runs short. (flash-next, retired, had 131,072 and a limit of 114,688, because llama.cpp's `--kv-unified`
  pool was shared by its two slots; ailab #1605.)

**From Claude Code.** Claude's own sub-agents (the Task tool) run on Claude models only: Claude Code sends them to
Anthropic, and the router has no Anthropic endpoint (llm-router#128 is the plan for one). The `local-model-agent`
skill (each user's `~/.claude/skills/`) and a block in `~/.claude/CLAUDE.md` tell Claude to run `local-agent` with
`run_in_background` and read its answer.

**Managed by** role `dev_worker`, `tasks/codex.yml`, while `dev_worker_codex_router_enabled` and
`dev_worker_codex_local_models_enabled` are both true:
- the profile file;
- the AGENTS.md and CLAUDE.md blocks (marker `local models`);
- the skill;
- `/usr/local/bin/local-agent` (`files/local-agent`), `/etc/qwen-agent.env` and `/etc/tmpfiles.d/qwen-agent.conf`
  (`tasks/qwen_agent.yml`, tag `qwen-agent`). The same file installs the recipe, and imports `tasks/pi_runtime.yml`
  (tag `pi`), which installs the Pi runtime under `/opt/qwen-pi`. Both are kept when the local models are off; the
  runtime is also installed while `pi` on PATH is on (next section).

All are removed when either is false. `dev_worker_codex_local_models_enabled: false` retires only the local models
and keeps the router and `dw-N`. List: `dev_worker_codex_local_profiles` in `defaults/main.yml`; a profile dropped
from it is removed too. Apply with `ansible-playbook dev-workers.yml -t codex`.
- A running TUI reads AGENTS.md and CLAUDE.md at its next session.
- `codex exec` reads the profiles on every run. A running TUI or app-server daemon reads them only at start, so `-p
  <name>` in a TUI needs `codex app-server daemon restart` (as the user, with no TUI attached) after the role writes
  a new profile.

**Limits.**
- Agents on these models get no web search and cannot start sub-agents of their own.
- A Codex conversation that has used GPT-family `custom` tools cannot continue on a local model: `custom_tool_call`
  is refused by name.
- Request bodies on these routes are capped at the Responses subset's 2 MiB, so a long session with many
  screenshots can reach it.

| symptom | cause / fix |
|---|---|
| `403 ROUTE_NOT_ALLOWED` naming `qwen-27b` | the key lacks the pointer: `PATCH /admin/v1/keys/<id>` with `routes: [dw-N, qwen-27b]` |
| `403 ROUTE_NOT_ALLOWED` or `404` naming `flash-next` | retired 2026-11-05: use `qwen-27b` (`codex -p qwen-27b`, `local-agent qwen-27b`) |
| `400 UNSUPPORTED_INPUT: custom_tool_call …` | the conversation started on a GPT model with custom tools; start a new one on the local model |
| `429 ... busy` on `qwen-27b` | both boxes are at their concurrency (4 each); with one box down, its sibling's queue holds the request up to 80 s first. Retry later |
| `413 PAYLOAD_TOO_LARGE … Responses subset` | the 2 MiB cap; start a fresh session (or `/compact`) |

#### Pi on PATH (since 2026-12-31)
Owner, 2026-12-31: "add pi in the command path on all dev workers and operator". On every dev worker and on the
operator VM, `pi` runs the Pi coding agent (`@earendil-works/pi-coding-agent`, the version pinned in
`files/tool-manifest.json`) on the LLM router, with the host's own router key, the way codex does:
- `/usr/local/bin/pi` is a small wrapper (`templates/pi-command.j2`) that runs `/opt/qwen-pi/current/bin/pi`. It is
  not a symlink, because `bin/pi` finds its release, and that release's own Node, from its own path.
- Each user's `~/.pi/agent/models.json` gets one provider, `llm-router`: `https://router.chifor.me/v1`, the Responses
  API, and `apiKey: "!/usr/local/bin/codex-router-key"`. That is codex's key command; Pi runs it on every request and
  caches nothing. Its one model is codex's (`dev_worker_codex_model`, `gpt-6.3-astra`). There is no route header, so
  the key's own route applies (`dw-N`, the codex pool), as for codex.
- `~/.pi/agent/settings.json` gets `defaultProvider: llm-router`, `defaultModel: <codex's model>` and
  `defaultThinkingLevel: <codex's effort>` (`xhigh`). A level Pi does not know (`ultra`) is left unset.
- Everything else in both files is the user's own and stays: other providers, other settings. The role rewrites a
  file only when its own part differs, so Pi's own rewrites cause no churn. The files are 0600, `~/.pi` and
  `~/.pi/agent` are 0700. All of this runs as the user (`become_user`), and a link among these paths is never
  followed. Its output names files only, never their content.
- A path the role cannot use (a link, not a JSON object, or the user may not read or write it) is left as it is. The
  rest of the converge goes on, and the run fails at its end, naming it (the last task of the role).
- On the operator VM: the Pi runtime and these files only (`roles/dev_operator` imports `pi_runtime.yml` and `pi.yml`).
  It gets no `local-agent`, no recipe and no Qwen model, following its no local-model agents decision.

Use: `pi` (interactive), `pi -p "<prompt>"` (one answer, then exit). `pi --model llm-router/<id>` needs the id in
`dev_worker_pi_router_models`.

**Managed by** role `dev_worker`, `tasks/pi_runtime.yml` and `tasks/pi.yml`, tag `pi`, while
`dev_worker_codex_router_enabled` and `dev_worker_pi_enabled` are both true (`defaults/main.yml`; the operator VM sets
it in `group_vars/operators.yml`). The router-key helper's two tasks in `tasks/codex.yml` carry the tag too, so
`-t pi` alone gives a host the key command and changes nothing else of codex's. Turn either off and the command, the
`llm-router` provider and the two defaults that name it go. The runtime is never removed, as before.
- Dev workers: `ansible-playbook dev-workers.yml -l dev-worker-N -t pi` (first with `--check --diff`).
- Operator VM: `just dev-operator -t pi`.

| symptom | cause / fix |
|---|---|
| `pi: command not found` | the host has not converged since 2026-12-31: `-t pi` as above |
| a missing-key error or `401` from `llm-router` | `/usr/local/bin/codex-router-key` fails: run it as the user (it prints the key, so pipe it to `wc -c`); see "Codex through the router" |
| the converge fails at its end, `Pi files left as they were: <path>: <reason>` | that path is a link, is not a JSON object, or the user may not read or write it: replace the link with a real file or directory, or fix or remove the file, as the user; then `-t pi` again |
| `pi` runs an older version | the runtime follows the manifest's pin; `-t pi` installs the new release and switches `current` |

### Optional: sandboxed separate agent account
To isolate the headless agent from `c4`'s sudo, set `dev_worker_agent_user: claude-agent` in
`group_vars/dev_workers.yml` and re-run. That restores the homelab two-user split: `claude-agent`
owns the credentials and runs ttyd + `claude-job@`, and `c4` gets read-only shared access (via ACL +
`CLAUDE_HOME`/`CODEX_HOME`). **Caveat:** read-only sharing means `c4` **can't refresh tokens** — log
in as `claude-agent` (`sudo -iu claude-agent`) and re-login when they expire (or grant `c4` write on
`auth.json`). The unified default avoids this entirely; only opt in if you specifically need the
sandbox.

## Credentials via OpenBao (ADR 0020)

Off by default (`dev_worker_enable_openbao: false`). When it is on, the worker stops carrying a
hand-distributed copy of the shared forge PAT and instead gets its **own AppRole identity** in
OpenBao, held by a root-owned `bao agent`. Three things change on the box:

- **`~/.git-credentials` becomes agent-rendered**, from `af/dev-workers/common` in the vault (or the
  slot's own document once cut over, `openbao-dev-workers.md`), instead of being written by
  `git_forge.yml` — whose SOPS path is gone, so a worker without OpenBao now stops there. Rotation
  becomes a vault + seeds change, not a playbook run against all six hosts.
- **`/usr/local/bin/cred` appears** for everything else: `cred list`, `cred get <name> <field>`, and
  `cred exec <name> <field> <ENV_VAR> -- <cmd>` — the last of which hands a secret to a child process
  without it ever appearing in the terminal, which is the form agents are told to prefer. It reads
  the agent's group-readable sink token, so users must be in the `openbao-agent` group (the role adds
  them; group membership needs a fresh login to take effect).
- **A managed block lands in each user's `~/.claude/CLAUDE.md`** documenting the above and stating the
  rule: never print credential values into the conversation, logs, or files — names and lengths only.

The vault is reached over the LAN at `https://openbao.lan.chifor.me:30820` (a NodePort on the Talos
node IPs, pinned in `/etc/hosts`), not over the Cloudflare tunnel. The tokens are **periodic**, so
they renew indefinitely with no max-TTL cliff.

Activation is not just a toggle: the cluster side (Service, cert SAN, provision Job, KV seeds) has to
land first, and each worker's secret-id is minted by hand once. Full ceremony, rotation, and failure
modes: **`docs/runbooks/openbao-dev-workers.md`**.

Since ADR 0028 the same plumbing also carries **read-only access to the running Strive platform** —
`/usr/local/bin/platform` (`kubectl`, `psql`, `pf`) against namespace `strive-ailab` and the platform
databases, with no secrets, no exec and no writes:
**`docs/runbooks/dev-worker-platform-access.md`**.

## Optional features (off by default)

Enable in `ansible/group_vars/dev_workers.yml`, add the secret, re-run `just dev-workers`:

| Toggle | Secret (in `dev-worker.sops.yaml`) | Notes |
|---|---|---|
| `dev_worker_enable_restic` | `dev_worker_restic_password` | Targets a restic REST server on the QNAP by default (`dev_worker_restic_backend: rest`); QNAP-side rest-server setup is out of scope. `nfs` and `none` backends also supported. |
| `dev_worker_enable_cloudflared` | `dev_worker_cf_tunnel_token` | Public access via CF tunnel + CF Access. |
| `dev_worker_enable_password_auth` | `dev_worker_admin_password` | Enables sshd PasswordAuthentication for c4. |
| `dev_worker_enable_herdr` | — (no secret) | PILOT — per-host in `host_vars/dev-worker-4.yml`, not group_vars. See § "herdr pilot" below. |
| `dev_worker_enable_openbao` | `dev_worker_openbao_credentials` (per-host `role_id`/`secret_id` map) | Per-VM OpenBao AppRole + `bao agent` + `cred` helper (ADR 0020). Not a pure toggle: the cluster side must be live and each worker's secret-id minted first — `docs/runbooks/openbao-dev-workers.md`. |

Create the encrypted secrets file:

```bash
cp ansible/secrets/dev-worker.sops.yaml.example ansible/secrets/dev-worker.sops.yaml
#   edit values, then encrypt in place (uses the .sops.yaml dev-worker creation_rule)
sops --encrypt --in-place ansible/secrets/dev-worker.sops.yaml
git add ansible/secrets/dev-worker.sops.yaml
```

## reviewers (dedicated PR-review VMs)

reviewer-1 (.24, claude persona) and reviewer-2 (.25, codex persona) — **vmid 4501/4502** on
ai-node3, 2 vCPU / 4 GiB FIXED, tofu module kubernetes/infra/reviewers, guest config
ansible/reviewers.yml (deliberately minimal: node + LLM CLIs, node_exporter, ufw, pr_reviewer
role — no docker/tmux/toolchains). Migrated off dev-worker-2/-3 2026-09-02 so reviews never
contend with feature work. Since 2026-10-26 both reviewers authenticate to llm-router using
their own keys (see "Router seats" below). The remaining Codex login on reviewer-2 belongs
to the LiteLLM publisher. Org webhooks 38/39 point at
.24/.25:8477; scrape via monitoring/reviewers-node.yaml (job=reviewer-node); the AI Lab Fleet
dashboard "PR Reviewers" row reads the packaged reviewer's reviewer_* textfile metrics (since the
2026-12-20 cutover; the stale reviewbot_* file is no longer read). Tofu state: applied from
the session scratchpad clone — hand the tfstate to the main checkout and verify a no-op plan
(same handover as env-pool; see backend.tf).

> vmid 4501/4502, NOT 4301/4302 — those are talos-agent-node-1/2. Pointing a reviewer apply at
> 4301/4302 is what destroyed the agent nodes and cost ~6h of agentforge downtime. Verify with
> `python scripts/node-ssh.py 192.168.0.4 "qm list"` before any destructive tofu run.

> **The reviewers converge daily — since 2026-09-16, and not before.** From 2026-09-03 to
> 2026-09-16 they converged NOWHERE, while both this runbook and the repo said otherwise. The
> repo's `scripts/fleet-converge-daily.sh` did run `reviewers.yml` (added 09-06), but Task
> Scheduler was not running the repo's copy: `ailab-fleet-converge` executes
> `wsl.exe -e bash -lc "~/.ailab-converge/fleet-converge-daily.sh"`, and that path held a
> STANDALONE copy frozen at 2026-09-03 13:26 which predated the reviewers step and never
> self-updated. Proof at the time: zero occurrences of `reviewer-1`/`reviewer-2` anywhere in
> `~/.ailab-converge/converge.log`, against two dev-worker PLAY RECAPs per run, and reviewbot.py
> on both hosts stamped from a hand-run rather than the 03:35 UTC converge (the "06:35" in the
> script is WSL-local, UTC+3).
>
> It stayed invisible because the same frozen copy predated two guards added in the same commit:
> no `set -o pipefail`, so a failed `ansible-playbook | tail` reported the status of `tail`; and
> no `exit "$rc"`, so Task Scheduler's LastTaskResult was 0 whatever happened. Three fixes were in
> main for ten days and none of them ever ran.
>
> **The scheduled path is now a bootstrap** (`scripts/fleet-converge-bootstrap.sh`): it updates the
> clone, copies the current converge script out to `~/.ailab-converge/.run-converge.sh`, and execs
> it — so the logic is always current main, and git never rewrites the file bash is mid-way through
> reading (which is why the converge script cannot simply be scheduled directly). The bootstrap has
> no logic of its own, so it cannot drift the way its predecessor did. Verified on install: the
> first run put `reviewer-1 : ok=40 changed=4` / `reviewer-2 : ok=42 changed=4` in the log for the
> first time, and surfaced a real `rc=4` that the old copy would have reported as success.
>
> To deploy a reviewbot change without waiting for 03:35 UTC, run the same entry point the
> scheduler does: `wsl.exe -e bash -lc "~/.ailab-converge/fleet-converge-daily.sh"`. The
> tolerant-diff-decode fix once went 22 hours undeployed while platform#1074 failed 66 times on
> both personas — that is the cost of assuming deployment happened. If you suspect drift:
> `ssh c4@192.168.3.24 md5sum /usr/local/lib/reviewbot/reviewbot.py` against
> `md5sum ansible/roles/pr_reviewer/files/reviewbot.py` on main.

### Stage the packaged reviewer or roll back

Use the same `pr_reviewer_mode` on both hosts. Quote `"off"` in YAML.

| Mode | `reviewbot.service` | `reviewer.service` |
|---|---|---|
| `legacy` (default) | Current service and hooks | Stopped and disabled if installed |
| `staged` | Current service and hooks | Installed, stopped and disabled |
| `off` | Stopped and disabled | Stopped and disabled |
| `packaged` | Stopped and disabled | Enabled and running on 127.0.0.1 port 8478 |

**Prepare while both hosts are still in legacy mode.** The owner-reviewed
`group_vars/reviewers.yml` pins the private reviewer wheel (v0.3.7 since 2027-01-01) and SHA-256 for both hosts.
The host checks its local wheel first. If the file is missing or fails SHA-256
verification, a host-local helper reads the packaged bot PAT and downloads over
HTTPS. The PAT stays on the reviewer. git.chifor.me serves the release download
directly (checked 2026-12-19). The helper also follows one redirect, but only to
`https://git.chifor.me/attachments/<uuid>`, where stock Gitea keeps release files,
and sends the token there only. Any other redirect, a second redirect, or a
checksum mismatch fails the play and leaves any previous wheel untouched.
<a id="reviewer-wheel-download-status"></a>**Download status: pre-seeding is optional; it stays the
fallback.** On 2026-12-20 the 0.3.1 converge's helper got HTTP 404 for the release asset. With each host's
packaged token (the file the unit loads as its `gitea_pat` credential), `GET /api/v1/user` named the
expected bot (`reviewer-claude` 47 on reviewer-1, `reviewer-codex` 48 on reviewer-2) and
`GET /api/v1/repos/cchifor/reviewer` answered 404: neither bot could read the private repository, and it
had no collaborators. Since 2026-12-20 (owner-approved) both bots are `read` collaborators of
`cchifor/reviewer` and nothing more (`scripts/owner-ops/reviewer-release-read.ops`, ailab #2564). The same
GET now answers 200 with `pull` only. The same day the cold-cache check below (the role's own helper and
the packaged token file, as root, into an empty temp directory) downloaded the 0.3.1 wheel on both hosts
(HTTP 200, 151,620 bytes, SHA-256 equal to the then-current 0.3.1 pin), and the 0.3.0 wheel too
(147,607 bytes, SHA-256 `e6b44a19…`, the 0.3.0 pin). A converge with a cold cache downloads the wheel
itself: the 0.3.2 converge did so on both hosts on 2026-12-21 at 00:28:47Z with each host's packaged
token and no pre-seed (SHA-256 `65e4bfe8…`, equal to the 0.3.2 pin; ailab #2573). The release table
under "Upgrading the packaged reviewer" gives the current pin and its rollback target. Keep pre-seeding
(recipe below) as the fallback: when the forge is unreachable or a download fails, and to stage a host
before its packaged PAT exists. That last case is staged mode only: packaged mode requires all three
credential files before it reaches the download, so a pre-seeded wheel does not replace a missing PAT
there. If a download answers HTTP 404 again, check with the packaged token on the host:
`GET /api/v1/user` must name the expected bot and `GET /api/v1/repos/cchifor/reviewer` must answer 200.

- `GET /api/v1/user` fails: rule out a forge outage first. A 401 or 403 with the forge up means the PAT
  is revoked, expired or lacks its read scope: rotate it in OpenBao (step 1); the grant is not the problem.
- It names another account: the token's identity is the problem, not the repository grant.
- It names the right bot and only the repository GET answers 404: read
  `GET /api/v1/repos/cchifor/reviewer/collaborators` (the workstation's `gitea-api.sh` can) and re-run
  the preset only if a bot is missing from it.
- Both answer 200 and the download still answers 404: the grant is fine. Check that the pinned version's
  release is published (a draft is visible only with write access) and carries the asset under the
  pinned file name.

```bash
# The cold-cache check, from ansible/: the role's own helper with the packaged PAT, as root, into an
# empty temp directory that is removed afterwards. It prints {"changed": true} and the SHA-256, never the PAT.
# The task fails (non-zero rc) if the download or the helper's SHA-256 check fails.
url=$(sed -n 's/^pr_reviewer_wheel_url: //p' group_vars/reviewers.yml)
sha=$(sed -n 's/^pr_reviewer_wheel_sha256: //p' group_vars/reviewers.yml)
host=reviewer-1  # repeat with reviewer-2
ansible "$host" -b -m shell -a "d=\$(mktemp -d) || exit 1; /usr/bin/python3 -I /opt/reviewer/fetch-wheel.py /run/reviewer-secrets/gitea_pat $url $sha \$d/w.whl && sha256sum \$d/w.whl; rc=\$?; rm -rf \$d; exit \$rc"
```

Reviewbot keeps its SOPS files under `/etc/reviewbot` throughout staging. Leave the hooks alone.

1. **Apply the operator IaC first.** Populate OpenBao KV v2
   `af/data/reviewers/<inventory_hostname>` with nonempty `gitea_pat`, `webhook_secret`
   and `router_key` for that persona. Grant each host's AppRole read access to its
   own document only within this subtree. Give the bot read access to the private release: an
   owner operation, `scripts/owner-ops/reviewer-release-read.ops`, which names `reviewer-claude` and
   `reviewer-codex` only (extend it for another persona); both hold it since 2026-12-20.
   Bootstrap reviewer-1 and reuse any existing reviewer-2 AppRole. Store each pair
   under `reviewbot_openbao_credentials.<inventory_hostname>.{role_id,secret_id}`
   in `ansible/secrets/reviewbot.sops.yaml` using SOPS. Preserve any existing
   `af/data/dev-workers/codex-auth` grant and login template. Check the live agent
   against inventory first. The checked-in router-only hosts have no single-seat
   login configured. Resolve any discrepancy before continuing.
2. **Enable the render on one host.** Set `pr_reviewer_packaged_secrets_from_openbao: true`
   in that host's reviewed host vars only after confirming the policy and fields.
   An unreadable template can stop all renders. From `ansible/` on the SOPS controller,
   outside scheduled convergence, run the commands below for reviewer-1, then reviewer-2.
   Keep the flag enabled for subsequent converges. The role checks an active agent's
   access before changing its configuration.
3. **Verify all three files** on each host. Require an active agent, nonempty regular
   files owned by root with mode 0600, and a healthy existing Codex render if configured.
   Check metadata only. Stop on any failure.

```bash
host=reviewer-1  # repeat with reviewer-2
ansible-playbook reviewers.yml -t openbao --limit "$host"
ansible "$host" -b -m shell -a '
  set -eu
  systemctl is-active openbao-agent.service
  for name in gitea_pat webhook_secret router_key; do
    f=/run/reviewer-secrets/$name
    test -f "$f" && test ! -L "$f" && test -s "$f" || exit 1
    test "$(stat -c "%U %a" "$f")" = "root 600"
    echo "$name OK"
  done'
```

**Packaged API tokens (before activation).** The packaged API (status, pause) requires
bearer tokens whose SHA-256 digests are listed in `/etc/reviewer/config.toml`. Generate one read and
one admin token **on the operator workstation** with the same release, for example in a throwaway
venv: `python3 -m venv /tmp/rv && /tmp/rv/bin/pip install --no-deps <the v0.3.0 wheel> &&
/tmp/rv/bin/reviewer token new --role admin` (it prints the token once and its digest). Never run it
through `ansible -m shell`, whose output and logs would capture the token. Keep each token in OpenBao
next to the operator's other credentials, never in git or on the host, and put only the digests in
`group_vars/reviewers.yml`:

```yaml
pr_reviewer_api_tokens:
  - {name: ops-read, role: read, sha256: "<64 hex>"}
  - {name: ops-admin, role: admin, sha256: "<64 hex>"}
```

The entries are rendered only in packaged mode, and packaged activation refuses to start without at
least one read and one admin digest. From staged on, a non-empty list is shape-checked (roles, unique
names, unique 64-hex digests with no whitespace), so a pasted token fails the play instead of reaching
a host.

**Pre-seed the wheel cache (cache warm, no credential).** Staging needs no packaged
secret when the pinned wheel is already in place: the host helper checks the cache first,
returns unchanged on a verified hit and never opens the PAT. Staged mode also checks no
credential file, and `/etc/reviewer/config.toml` validation reads none. This lets a host be
staged before the OpenBao IaC (steps 1-3) exists. The helper re-verifies the SHA-256 on every
converge, so a damaged copy fails closed instead of installing. With the PAT rendered, a cold cache
downloads the wheel ([download status](#reviewer-wheel-download-status)); a staged host without it
needs a re-seed after a host rebuild or anything that clears `/opt/reviewer`. A host with neither a
verified cache nor the PAT fails its converge with a message pointing here (reviewbot keeps running,
but that host's later tasks wait for the fix).

```bash
sha=0ddd6803b53a42753420b168057b355579b549b2d5904f73bee7db891b72ce83
wheel=reviewer-0.3.7-py3-none-any.whl
echo "$sha  $wheel" | sha256sum -c -          # the local copy; stop on FAILED
host=reviewer-1  # repeat with reviewer-2
# The wheel and the helper need Python >= 3.11 (requires-python, hashlib.file_digest).
ansible "$host" -m command -a "/usr/bin/python3 -c 'import sys; print(sys.version); sys.exit(sys.version_info < (3, 11))'"
ansible "$host" -b -m file -a "path=/opt/reviewer state=directory owner=root group=root mode=0755"
ansible "$host" -b -m file -a "path=/opt/reviewer/$sha state=directory owner=root group=root mode=0755"
ansible "$host" -b -m copy -a "src=$wheel dest=/opt/reviewer/$sha/$wheel owner=root group=root mode=0644 checksum=$(sha1sum "$wheel" | cut -d' ' -f1)"
ansible "$host" -b -m shell -a "echo '$sha  /opt/reviewer/$sha/$wheel' | sha256sum -c -"   # fails on mismatch
```

`group_vars/reviewers.yml` sets `pr_reviewer_mode: staged` for both hosts (the role requires the
same mode on both, so this cannot be flipped per host). **Suspend the scheduled converge first**,
so the operator, not the 06:35 workstation-time run (04:35Z in winter), stages each host after its
idle check. `ailab-fleet-converge` converges the WHOLE fleet (dev-workers and reviewers), so the
suspension pauses scheduled convergence everywhere: keep it short and bounded.

1. Pre-seed and verify both hosts as above (a host whose packaged PAT is rendered can instead
   download the wheel in the converge, see [download status](#reviewer-wheel-download-status)).
2. Make sure no scheduled run is in flight: `wsl.exe -e bash -lc "flock -n ~/.ailab-converge/.lock true"`
   must succeed (the daily script holds that lock while it runs; if it is busy, wait for it), and the tail
   of `~/.ailab-converge/converge.log` must show the last run finished.
3. On the workstation: `schtasks.exe /Change /TN ailab-fleet-converge /DISABLE`, then confirm
   `schtasks.exe /Query /TN ailab-fleet-converge /V /FO LIST` shows `Status: Disabled`.
4. Merge the change. Stage reviewer-1, verify it, then reviewer-2 (below).
5. For initial staging only, re-enable **before the next scheduled window** (06:35 workstation time), whatever the outcome:
   `schtasks.exe /Change /TN ailab-fleet-converge /ENABLE`, and confirm `Status: Ready`. If either
   host failed, revert the mode change to `legacy` (and converge) first; if the revert cannot land
   in time, re-enable anyway: the scheduled run then fails closed on a cold host and still converges
   every other host. During the full cutover, only G or H below may resume the scheduler.

Once the change is merged, the `-e pr_reviewer_mode=staged` override below is redundant but
harmless.

**Stage one idle host at a time** after both pass. Use the same mode override for
the whole inventory and limit execution to one host. Check the live queue immediately
before each play. Wait if any job is running or posting. Proceed to reviewer-2 only
after verifying reviewer-1.

```bash
host=reviewer-1  # repeat with reviewer-2
ansible "$host" -b -m command -a "python3 -c '
import sqlite3, sys
db = sqlite3.connect(\"file:/var/lib/reviewbot/state.sqlite?mode=ro\", uri=True)
busy = db.execute(\"SELECT count(*) FROM jobs WHERE state IN (?,?)\", (\"running\", \"posting\")).fetchone()[0]
print(busy)
sys.exit(busy != 0)'" &&
  ansible-playbook reviewers.yml -t reviewbot --limit "$host" -e pr_reviewer_mode=staged
ansible "$host" -b -m command -a 'systemctl show -p Id,UnitFileState,ActiveState reviewbot.service reviewer.service'
```

Require a successful recap, `reviewbot.service` enabled and active, and
`reviewer.service` disabled and inactive. Confirm the wheel checksum and config
validation tasks succeeded. The first download needs the PAT. Each staged or
packaged converge validates `/etc/reviewer/config.toml` with the selected wheel in
`/opt/reviewer/<sha256>`, even after a wheel-only upgrade. Each host needs one router
seat with `router_url`, `route` and a nonempty `models` map. Never start a second publisher
as a test. To persist staging after both hosts pass, set `pr_reviewer_mode: staged` in
the owner-reviewed `group_vars/reviewers.yml`. The daily converge reads main.

Legacy and staged can converge one host at a time while the packaged unit is stopped
and disabled or absent. For `off` and `packaged`, the inventory group `reviewers` must
match `pr_reviewer_expected_hosts` exactly. Run both reviewer-1 and reviewer-2 in the
same batch without `--limit`. Check that both hosts appear in the recap.

After starting or restarting each packaged unit, the role waits up to 30 seconds for
TCP connections to `127.0.0.1:8478`, waits another three seconds and checks that systemd
still reports `active`. Both hosts must pass before the role clears
`/etc/reviewer/restart-pending`. On failure, legacy stays stopped. Check
`journalctl -u reviewer.service` on both hosts, fix the cause and rerun the play with
the intended settings. Leave the marker in place through staging, failures and retries.

**Keep production staged until the [full reviewer cutover](#full-reviewer-cutover).**
Staging reserves `cchifor/forge`. Packaged mode requires an empty reservation
list and uses the coordination policy for multipart review.
The private `pr_reviewer_coord_repo` stays outside org automation. Every entry in
`pr_reviewer_reserved_repos` must also appear in `pr_reviewer_repos`. Both staged and
packaged require paths for `gitea_pat`, `webhook_secret` and `router_key`. Before stopping
legacy, packaged mode checks that each source is a nonempty regular file. Systemd reads
the files on service start.

**Cold boot with OpenBao.** The files under `/run/reviewer-secrets/` disappear
on reboot. The agent starts before it finishes rendering them. In staged and
packaged modes with the flag enabled, the role installs a oneshot dependency
called `reviewer-secrets-ready.service`. Each start of `reviewer.service` waits
up to 120 seconds for all three files to be regular, nonempty and free of
symlinks before systemd copies them with `LoadCredential`. Staging leaves both
units idle. If the wait times out, the dependency blocks startup. The reviewer's
`Restart=on-failure` covers process failures and cannot retry a failed dependency.
Check `journalctl -b -u openbao-agent -u reviewer-secrets-ready`, fix the render
and repeat the metadata checks above. Only in packaged mode, with reviewbot
stopped and disabled, run `sudo systemctl start reviewer.service` and check its
status and loopback listener.

**Rotate credentials on an active packaged host.** Systemd copies the PAT,
webhook secret and router key into the service's private credential directory
at startup. A running reviewer keeps the old copies after OpenBao replaces
the source files. A normal unchanged converge can also leave it running.
Restart manually once per rotation. The three files render independently, so a
restart after each write could interrupt a review and load a mix of old and
new values.

1. Schedule a quiet window, pause the reviewer and drain in-flight reviews.
   For webhook intake, coordinate the secret change with the sender. Keep the old PAT and
   router key valid until the replacement works where overlap is possible.
2. Update the host's KV document, wait for the changed files to be replaced
   and check their timestamps and metadata as above. Never print their contents.
3. On that host run `sudo systemctl try-restart reviewer.service`, then
   `systemctl is-active reviewer.service`. This leaves a stopped service stopped.
   In packaged mode require an active service and a listener on `127.0.0.1:8478`.
   Resume and confirm discovery, signed delivery if enabled and a successful review
   before revoking superseded credentials. In legacy or staged mode leave the
   packaged unit stopped. Its next start will load the current files.

**Packaged intake**

Set `pr_reviewer_packaged_intake: poll` for both hosts in the cutover inventory.
Polling needs no ingress or org hook lookup. Keep all three OpenBao credentials,
including the webhook secret. Set `pr_reviewer_packaged_reconcile_s` to an integer
from 30 to 300 seconds (the longest cycle, jittered to 360 s, plus scan time stays under
the 600 s `ReviewerDiscoveryStale` threshold). At the default of 60, allow roughly 48–72 seconds plus
scan time for pickup of new PRs and heads. The delay starts after each sweep
and the loop checks every five seconds. Watch scan duration and Gitea 403/429
responses. Legacy and staged reviewbot retain their five-minute interval and
hook checks.

**Webhook prerequisites** apply whenever you select the default
`pr_reviewer_packaged_intake: webhook`, including a later switch from polling.
Prepare a signed org hook per host and set `pr_reviewer_hook_check_token` from
an org-owner read credential on the controller.

The role leaves `pr_reviewer_packaged_ingress_ready` false and provisions no proxy.
First configure a TLS proxy on each host that forwards Gitea's `POST /webhook/gitea`
to `127.0.0.1:8478` with the body and signature intact. Forward only that route.
Keep the API and token-free `/metrics` on loopback. Restrict access to Gitea,
verify the path, and set each host's `pr_reviewer_packaged_webhook_url` to its exact
`https://<host>/webhook/gitea` URL. Set the readiness flag true only after verification.
Before stopping reviewbot the controller checks the org for an active hook at that
URL with all four required pull-request events. The legacy hook opt-out does not
apply. Verify signed delivery after activation.

**Roll back staging** with `ansible-playbook reviewers.yml -t reviewbot -e pr_reviewer_mode=legacy
-e pr_reviewer_max_diff_bytes=400000` and repeat the status check. The cap goes back to 400000 because the
legacy chunk adapter uses it as its part size; the role refuses legacy or staged above that. Restore legacy in the scheduled inventory too. Installed files
stay in place. The packaged credentials can keep rendering independently.

**Undo the OpenBao opt-in** only after returning to legacy. Set the flag false in
host vars. For a shared agent, rerun the limited `-t openbao` play and verify the
Codex login still renders before removing the packaged KV grant. For an agent
dedicated to packaged credentials, disable and stop `openbao-agent.service` manually
before withdrawing its AppRole. With both render flags off the role leaves it alone.
Remove the three unused files from `/run/reviewer-secrets/` once their writer has
stopped. If health verification rolled back a shared agent, correct the cause and
rerun the Codex-only play promptly to resume login refresh.

### Full reviewer cutover

**Owner decision, 2026-12-19.** Move both kinds and all eleven repositories together,
including `cchifor/forge`. **5b-canary.md is superseded.** Disregard the split, the
seven-day wait and the Forge-only restart in older operator notes and reviewer
operations. Use the coordination and policy checks from 4a/4b and rehearse this
full transfer and rollback in isolation using 5a with the new release. Keep a
change record with UTC timestamps, revisions, host names, checksums and outcomes.
Keep credentials out of evidence, shell history, process arguments and logs.

For a **HOLD** on first activation, set `pr_reviewer_review_approve: false` for
both hosts in `ansible/group_vars/reviewers.yml` (the window inventory; default
`true`). It must be a real boolean: on the command line `-e pr_reviewer_review_approve=false`
passes the string `"false"` and the play refuses it, so use
`-e '{"pr_reviewer_review_approve": false}'` or a vars file. Bots then post final
reviews as `COMMENT`. Clean markers still count as verdicts. **The engine never
requires an official approval:** `maybe_merge` merges on clean persona verdicts at
the head plus `matching_finals`, which also accepts legacy small finals without a
digest. A HOLD `COMMENT` final with a clean marker is therefore merge evidence. Only
Gitea's branch protection can still refuse the merge: `required_approvals` differs
per repository (specpulse and platform require approvals; repository-template
requires none), and `protected_file_patterns` refuses every non-admin merge that
touches a listed file (HTTP 405), whatever the approvals. Dismissing an approval
removes its branch protection credit while preserving its marker credit. To lift
the HOLD, set `true` and run the role on both hosts. Heads reviewed during the
HOLD keep their clean-marker verdict and are not reviewed again, so they never
receive an official APPROVE: where protection requires approvals, push a fresh
head or obtain independent approvals. Never treat "no official approval" as a
merge guard: veto with `no-automerge` instead.

#### Before the window

- The **0.3.0** wheel and SHA-256 were pinned for the cut-over (the first row of the release table
  under "Upgrading the packaged reviewer"; the current pin is that table's last row; release
  [v0.3.0](https://git.chifor.me/cchifor/reviewer/releases/tag/v0.3.0), tag at
  `96446338b1d4f4c0210338b6cebd81bee920009c`, built reproducibly with
  `SOURCE_DATE_EPOCH` set to the commit time). Pre-seed it on both hosts with the
  recipe above and the 0.3.0 row's values, converge staged, then verify the wheel, `reviewer --version` (0.3.0),
  config validation, both legacy units active and both packaged units stopped and
  disabled. Do **not** add `multipart_default` or `multipart_strict_repos` to the
  coordination policy until **both** hosts report `reviewer --version` 0.3.0: 0.2.0
  rejects both keys (see "Both hosts must run reviewer 0.3.0" below).
- Verify OpenBao renders on **both** hosts as above. Run the cold-cache check under
  [download status](#reviewer-wheel-download-status) on both (the grant it needs is in place since
  2026-12-20); where it fails, pre-seed the wheel.
  Confirm the actual identities and routes (reviewer-1, claude, reviewer-claude
  47, pool-claude and reviewer-2, codex, reviewer-codex 48, pool-codex).
  Check access and branch protections for every target. Preserve reviewer-2's
  separate publisher and all agent grants.
- Use `reviewer token new --role read` and `reviewer token new --role admin`
  through the protected operator workflow. Store the bearers separately. Set
  `pr_reviewer_api_tokens` in the reviewed window inventory to a list of
  `{name, role, sha256}` entries with unique names and distinct 64-hex digests.
  Include at least one read and one admin role. Replace every draft placeholder.
  Staging checks the shape of any populated list. Only packaged mode renders
  `[[api.tokens]]` and requires both roles.
- Verify private `chifor/reviewer-coord` outside org automation, owner-only
  `main` (including merge and force push), only the two bots as write collaborators,
  no hooks, automation or tag restriction.
- **Both hosts must run reviewer 0.3.0 before the owner writes either new key**
  to coordination `policy.json`. Older readers reject them. Run the pinned CLI on
  each staged host and verify its version and policy read with the old policy
  first. Keep both packaged daemons stopped until activation. Then enable large
  PR review for **all** repositories in the v2 policy with these JSON fields.

  ```json
  {
    "multipart_default": true,
    "multipart_strict_repos": ["cchifor/forge"]
  }
  ```

  Only Forge uses strict raw-diff mode. Preserve `automerge=false`, both required
  kinds, all author, guard and owner-path rules, the reserved login prefix
  `reviewer-` and the epoch. Read back the same root policy as owner and both
  bots. Validate on both 0.3.0 installations and record commit, digest and epoch.
- Confirm polling in the window inventory. Have the org owner verify and record
  legacy hooks 38 and 39 and their respective 8477 URLs in Gitea. Leave them
  active until both bots stop. If using webhooks instead, meet the webhook
  prerequisite above and keep the new hooks inactive until activation.
  Check node_exporter, logs, alert rules and the recovery console.
- Prepare the owner-reviewed inventory revisions and confirm how the owner can
  land them under branch protection after the freeze. Keep the scheduler
  suspended through validation or completed rollback and verified inventory
  on main, even across scheduled runs. This suspends the whole fleet.

#### Upgrading the packaged reviewer

One procedure for every release. The table gives each version's wheel and what to verify; the
**rollback** target is the row above.

| Version | Pinned | Wheel SHA-256 | Changes | Version-specific check |
| --- | --- | --- | --- | --- |
| 0.3.0 | 2026-12-19 (live at the 2026-12-20 CUT) | `e6b44a19c743d5fec297acc2ed470b1350611c5525089eb47110839be3f50f53` | multipart review (ADR 0020) | — |
| [0.3.1](https://git.chifor.me/cchifor/reviewer/releases/tag/v0.3.1) | 2026-12-20 | `20f83fb33ec6920bc16cb22918d576ab1e1dfa895d3a280f44b175f2e7da4867` | per-model `model_inflight`, `model_busy_seconds_total`, `model_calls_total` (reviewer #41); `export-coord --skip-closed` (#42); one-page Gitea review lists read twice when hiding rows or near the limit (#43, fixes #39) | `reviewer_model_busy_seconds_total` for every configured seat and model (new in 0.3.1, emitted from startup) |
| [0.3.2](https://git.chifor.me/cchifor/reviewer/releases/tag/v0.3.2) | 2026-12-21 | `65e4bfe8cfcf2608e6fe4105bf65b3be2a831020b04758351ac8efe511cff38b` | multi-page Gitea review lists read backwards so the merge guard cannot miss an objection; a review list without `X-Total-Count` refuses (reviewer #44); refusal cleanup recovers on fresh evidence and parks on throttles, one unreadable PR no longer blocks other rights (#37) | none beyond the common checks: the running-version proof is the unit's start time |
| [0.3.3](https://git.chifor.me/cchifor/reviewer/releases/tag/v0.3.3) | 2026-12-21 | `e9cccebf04b63c7ea3b9c82ee498ac6c9e5676be3111e5f33290198900fb7eab` | one rejected answer in a large (multipart) review repeats that call once instead of failing the whole review; the prompts state every answer limit; rejections name the limit and part (reviewer #50) | none at startup: `reviewer_multipart_rejections_total` appears only with the first rejection, so the running-version proof is the unit's start time |
| [0.3.4](https://git.chifor.me/cchifor/reviewer/releases/tag/v0.3.4) | 2026-12-22 | `2fa5c5c961c2ea8c8989d3e1fc2f11cb4b1dca94718a6181895bca6133468c23` | a Gitea CI-status or open-PR list that changes between pages still holds, but the first two in a row are quiet (`forge.list_changed`, `forge_list_changes_total`) instead of a warning and `forge_errors_total` (reviewer #52, ADR 0015 amendment); a refused merge logs `merge.refused` with the PR, head, status and a fixed reason such as `outdated-branch` (#54) | `reviewer_forge_list_changes_total{collection,outcome}`: four series at 0 from startup (new in 0.3.4); `merge.refused` appears only with the first refused merge |
| [0.3.5](https://git.chifor.me/cchifor/reviewer/releases/tag/v0.3.5) | 2026-12-23 | `3a6ffa56ae6240de9c444c5b7fc11cb6c6d3dc85602018657d301fea54434d57` | an over-deep JSON body from the forge, the policy, a webhook, the router or a CLI seat reads as unparseable instead of raising `RecursionError`; error bodies are read after leaving the HTTP error's handler; a request `http.client` refuses fails as `<method>: invalid request`; MCP answers over-deep bodies, nested or empty batches and ids that are not a string, finite number or null with JSON-RPC errors (reviewer #61, fixes #53); a forge token, `oauth-token` or router key file with whitespace, a control or a non-ASCII character inside is refused where it is read, naming the file and never the value: a bad forge token stops startup, a bad seat credential parks the seat (#62, fixes #58); a coordination tag the forge lost stops its PR as `coord-lost` before any lease wait, claim or model run: nothing is written, it counts once in `forge_errors_total{op="claim"}`, logs once naming the restore procedure and stays in the queue age; a tag create answered 2xx or 409 that never reads back is counted and parked; the chart's claude default is `replicas: 1` (reviewer #65, fixes #63; ADR 0021) | none at startup: `coord-lost` and `forge-fault` appear only on a lost tag or a create that never reads back, so the running-version proof is the unit's start time; also no credential refusal in the journal since the start and no seat parked as a login failure in `reviewer_status` (#62) |
| [0.3.7](https://git.chifor.me/cchifor/reviewer/releases/tag/v0.3.7) | 2027-01-01 | `0ddd6803b53a42753420b168057b355579b549b2d5904f73bee7db891b72ce83` | a maintenance release of 0.3.5, cut from its tag (it does not contain 0.3.6, the router's typed answers): a required Gitea status context needs a real `success` before a merge. Gitea's combined state counts `skipped` as a pass, so a head whose required CI never ran (pushed while its PR targeted another branch, or a `[skip ci]` commit) merged on 2027-01-01. After a combined `success` the gate reads the base branch (`GET /repos/{r}/branches/{b}`) and holds the PR as `ci-pending` unless each required glob matches a context with `success`; skipped still passes beside a success and for contexts no glob requires; no rule or no required contexts: unchanged; an unreadable or contradictory rule holds (reviewer #75, the same change on main as #74; its ADR 0022). The release workflow now builds the wheel twice and attaches it and its `.sha256` to the release | none at startup: only a held head logs, once, at WARNING: `merge <repo> held at <head> (base '<base>'): required check ... has no success (skipped/missing)`, and the PR holds as `ci-pending`. So the running-version proof is the unit's start time and `reviewer --version` |

From 0.3.1 on, every wheel is built reproducibly from its tag (two clean builds identical; the served
asset hashes the same; from 0.3.7 on the release workflow does both builds and attaches the wheel and its
`.sha256`; 0.3.6 was never pinned, so 0.3.7's rollback is the 0.3.5 row). Reproduce a wheel as a normal
user: built as root, 0.3.7 keeps `git archive`'s 0664 mode on its licence file and hashes differently
(`d2c2037f…`), which is a root build, not a tampered asset (cchifor/reviewer #76). No release changes policy, configuration, the coordination tags or the rules
between instances (0.3.5 adds a local stop on lost tags to the protocol document), so each one
interoperates with the row above it. These statements do not cover 0.3.0, which introduced the multipart
policy keys (ADR 0020) through the cut-over; a future release that changes policy or a state format gets
its own procedure here. The window conditions below (DECISION E, A onward) governed the
legacy-to-packaged cut-over, not these upgrades; the operator schedules each one under the owner's
standing approval for ailab changes.

Verification records, each tied to the code it passed at (all commits are ancestors of the release tag):
- 0.3.1 (tag on `4d15523`): `/workspace/archive/llmr-tools/briefs/r031-verify-draft3-result.md`
  (reviewer #43, PASS-WITH-NITS at `54bcd17`; its small-page-size nit closed by the merged 25-deletion
  bound) and `/workspace/archive/llmr-tools/briefs/r031-verify-export2-result.md` (reviewer #42,
  PASS-WITH-NITS at `a7cfb60`).
- 0.3.2 (tag on `7a9cff1`): `/workspace/archive/llmr-tools/briefs/r032-verify-pages-result.md`
  (reviewer #44, PASS-WITH-NITS at `5d0e12b`; its two nits closed in `e64e2da`, a test variant with Link
  headers and two guards the verifier showed unreachable removed) and
  `/workspace/archive/llmr-tools/briefs/r032-verify-refusal-result.md` (reviewer #37, PASS-WITH-NITS at
  `b8854f4`; its nits closed in `40dc609`, a test error shape and ADR 0003's status line).
- 0.3.3 (tag on `8c86f68`, the merge of `7eb9862` with an identical tree):
  `/workspace/archive/llmr-tools/briefs/r033-verify-result.md` (reviewer #50, PASS at `7eb9862`).
- 0.3.4 (tag on `ddd003d`): `/workspace/archive/llmr-tools/briefs/r034q-verify-result.md`
  (reviewer #52, PASS-WITH-NITS at `d14cbca`; its nits closed in `a4f8432` and `979f184`) and
  `/workspace/archive/llmr-tools/runs/mr-review2-codex.md` (reviewer #54, MERGE WITH NITS at `b5271b9`;
  its nits closed in `4e3a645`). The combined code: `/workspace/archive/llmr-tools/runs/r034-tag-equiv.log`
  (merge-gate and discovery differentials at the tagged tree `ddd003d`: byte-identical to #52 alone, 0
  mismatches against 0.3.3) and
  `/workspace/archive/llmr-tools/runs/r034-zeroinit-codex.md` (the startup counters, MERGE WITH NITS at
  `1e47544`; its nit closed in `5acd299`).
- 0.3.5 (tag on `09fdab9`):
  - reviewer #61: `/workspace/archive/llmr-tools/runs/followups-034/r5-a-codex.md` (MERGE WITH NITS at
    `b831b71`; its nits closed in `4b30d3c`).
  - reviewer #62 (fixes #58): `/workspace/archive/llmr-tools/runs/followups-034/r5/b-codex.md` (Codex round 2,
    changes needed at `8d02e8a`; findings 1, 2 and 6 closed in `0b63a46`, the three pre-existing ones tracked
    in #60). `0b63a46` was re-checked afterwards: `/workspace/archive/r62-recheck/fable-brief-answer.md`
    (Fable APPROVE: findings 1, 2 and 6 closed with no regression, no credential format that worked on 0.3.4
    refused, findings 3 to 5 cannot affect a deployed credential file; the credential tests pass at the tag).
  - reviewer #65 (fixes #63): `/workspace/archive/llmr-tools/briefs/acquire-63-delta-fable-answer.md` and
    `/workspace/archive/r63dl-attack/` (Fable APPROVE and the adversarial review APPROVE at `f8251d6`, the delta
    over `16e1342`, whose final gates are `/workspace/archive/llmr-tools/briefs/acquire-63-final-fable-answer.md`
    and `/workspace/archive/r63fin-attack/`; the remaining nits are reviewer #67).
  - The combined code: `/workspace/archive/llmr-tools/runs/r035-tag-equiv.log` (merge-gate and discovery
    differentials at the tagged tree `09fdab9`: byte-identical to 0.3.4, 0 bugs in 400 and 2000 scenarios and
    2400 sweeps).
- 0.3.7 (tag on `421a86d`, the merge of `e85588a` with an identical tree):
  - reviewer #75 and #74 (the same commits on main): Codex in three rounds, then a confirmation at the final
    heads, APPROVE WITH NITS at `e85588a` and `7904240`, and Fable APPROVE WITH NITS on the same heads. The
    verdicts and each round's findings with their fixes are comments on both PRs; the remaining nits go to
    main for 0.3.8. The tests and mutants (each fix reverted fails its tests) ran on dev-operator.
  - The wheel: `dev-operator:~/evidence/reviewer-0.3.7/rebuild.log` (sha256 `5a4dcc3d…`).
    - It records the release job's two identical builds and its byte-for-byte read-back of both assets.
    - Rebuilt from an exact archive of the tag (tree `ead5ac3`): as a normal user on the Ubuntu 24.04 host, and
      as uid 1000 in `python:3.12-bookworm`, the same `0ddd6803…`. As root in that container, `d2c2037f…`, which
      differs only in the licence file's mode (0664 against 0644).
    - Both hosts fetched the served asset with the role's `fetch-wheel.py`, which verified `0ddd6803…`.

**From 0.3.5 on, one process per persona.** reviewer-1 runs claude and reviewer-2 codex, one instance
each; `scripts/tests/test_reviewbot.py` fails if the inventory gains a second host of either persona. The
reviewer's precondition (its `docs/operations.md`, "Lost coordination tags"; reviewer #64) also excludes a
cold restart or an overlapping rollout while a review POST may still be in flight: a coordination tag the
forge lost in that window can let a second review post. The drain in step 3 is what makes a planned
restart safe. Restarts that bypass it: a scheduled converge that changes the config, the policy or the
unit; `Restart=on-failure` after a crash; a host reboot. Keep the scheduled converge suspended across a
window, and after any undrained restart check `reviewer_attention` and `reviewer_status` for `coord-lost`
before relying on the instance.

**Merging the pin is the rollout:** the daily converge applies main to both reviewers, so the pin
lands only after both are drained, with the scheduler suspended from before the merge until the
upgrade, or its rollback, is verified.

1. Let the converge download the new wheel with the packaged PAT (possible since 2026-12-20, see
   [download status](#reviewer-wheel-download-status)), or pre-seed it on both hosts as a fallback or
   to keep the forge out of the window. When pre-seeding, take `sha` and `wheel` from the NEW release's
   row in the table (or the pin PR's branch), not from main: this step runs before the pin merges, so
   main's recipe still names the current version. Either way, confirm the SHA-256 equals the
   `pr_reviewer_wheel_sha256` the pin PR sets. Confirm the **rollback** wheel (the table's previous
   row) is still on both hosts under `/opt/reviewer/<sha256>/` and verifies with `sha256sum -c`, so a
   rollback converge does not depend on the forge (a rollback is when the forge must not be a
   dependency); else pre-seed it too. The role never prunes old wheel directories.
   Run the credential check ("The credential check" below) on both hosts as a pre-flight: the unit's
   start guard refuses to start the new version as well as the old one on a file that fails it, so
   fix any `FAIL` at its source before the window.
2. Suspend the scheduled converge as in "Suspend the scheduled converge first" above: confirm no
   run is in flight (the `flock` check and the log tail), then disable `ailab-fleet-converge` and
   confirm `Status: Disabled`. This pauses scheduled convergence for the whole fleet: keep it short.
3. Pause and drain both instances through the admin API (`reviewer_pause`, then `jobs` 0 and the
   router's open calls 0), as for the CUT converge. Also require `reviewer_status` to show empty
   `held_rights` and `unanswered` for every forge on both: a POST that timed out stays in `unanswered`
   after its job ends, because the forge may still be processing it. Resolve it on evidence first (its
   marker landed, or the reviewer's resolve procedure), and restart neither instance while either list
   is non-empty. **The pause covers only the drain:** it is held
   in memory, so the restart in step 4 clears it, and from that restart both instances run the new
   version with `approve = true` until step 5 passes or fails. Run step 5 at once after the converge.
4. Only now merge the pin to main, and converge both hosts in one batch from main. A pin change
   must restart the service on each host.
5. Verify on both, immediately: `reviewer --version` reports the new version (the installed
   executable); the unit is active **and** started after the install (`systemctl show reviewer -p
   ActiveEnterTimestamp` later than the converge's install task, or `reviewer_uptime_seconds` below
   the time since then), so the running process is the one installed; the table's
   version-specific check; `approve = true`; and the policy digest unchanged. A metric check reads
   the instance's own `/metrics` on the host at once, or allows up to two minutes for the node
   exporter's 60 s textfile write and the next scrape before counting an absence in Prometheus as
   a failure (0.3.1's series showed 9 s after its restart). An instance the converge did not
   restart still runs the old version: that is a failed check, never a reason to resume it.
6. On any failed check other than a credential refusal (see "A credential refusal is never a reason
   to roll back" below), pause the affected instances again through the API (`reviewer_pause`; the
   restart cleared it) and roll back (below). Otherwise confirm healthy sweeps and that
   `reviewer_status` reports `paused: false` on both. Every instance that passed step 5 was
   restarted, which cleared its pause; one that reports `paused: true` was paused again by hand
   after the restart, and only that one is resumed through the API.
7. Require `/etc/reviewer/restart-pending` to be absent on both hosts (a refused or failed start
   leaves it), then re-enable `ailab-fleet-converge` and confirm `Status: Ready`, after step 6 or
   after a verified rollback, and before the next scheduled window.

Rollback, with the scheduler still suspended: pause and drain both (step 3), confirm the rollback wheel
is pre-seeded and verifies on both (step 1), run the credential check (below) on both hosts as a
pre-flight (the unit's start guard enforces it at the start), merge the revert of the pin to main,
converge both hosts the same way, verify as in step 5 for the previous version (with that row's check),
then step 7. The scheduled converge stays suspended until the revert has merged, even past the window.
The revert changes the pin values only: the wheel URL and SHA-256 in `group_vars/reviewers.yml`, the two
test pins, and in this runbook the pre-seed recipe values (`sha=`, `wheel=`, which `test_reviewbot.py`
holds to the pin) and the current-version line. It keeps this guidance and the inventory test; a full
revert of the pin PR would remove both. The restart clears the pause again. From 0.3.1 on, each release
reads everything the next one wrote (no state-format change).

**A credential refusal is never a reason to roll back.** If 0.3.5 refuses a credential, suspend the
scheduled converge first if it is not already suspended (a seat can park outside an upgrade window; as
in step 2), then hold that instance (see "Hold and release an instance" below) before repairing
anything. When its starts are
refused (the unit fails to start on the forge token or on its start guard), hold it at once: there is
nothing to pause, and `disable --now` also stops `Restart=on-failure` from retrying the start every
10 s. When a seat parks as a login failure, the instance is still running: pause and drain it as in
step 3 first, then hold it. Then repair the credential at its source (OpenBao) and prove the host has
the repaired file: with the instance held, remove the rendered file, restart `openbao-agent`, wait until
the file exists again, and run the credential check below. (`-t openbao` with an unchanged agent
configuration restarts nothing, and its file check reads metadata only; a packaged converge with
`--limit` fails the fleet assert.) Settle every outstanding POST as in "Settle every outstanding POST"
below (after a drain that ended with empty `held_rights` and `unanswered`, as in the parked-seat case,
nothing since that verified drain is outstanding). Then release the hold and end the credential path
with a drained, successful converge of both hosts, which enables and starts the held unit. A refused
start leaves `/etc/reviewer/restart-pending` on both hosts (the converge stops on any error), so that
converge restarts both: require the marker to be absent on both before step 7 restores the scheduler.
In the parked-seat case after a successful activation the marker is already gone ("Clear the pending
restart only after successful activation") and the peer's unit is unchanged, so the converge starts
only the repaired instance and the peer keeps running, still paused from its drain. Verify the repaired
instance as in step 5, and resume a drained, unchanged peer through the API (`reviewer_resume`) as in
step 6. The journal of the
latest attempts shows any refusal, naming the file and never the value (a refused start has no new
`ActiveEnterTimestamp`, so read the last lines):

```bash
journalctl -u reviewer.service -n 50 \
  | grep -E 'FAIL [a-z_]+|contains whitespace, a control or a non-ASCII character|contains a line break|is not UTF-8 text|status=243/CREDENTIALS|Failed to set up credentials'
```

A missing source, or a source symlink, never reaches the guard on these hosts. Both set
`pr_reviewer_packaged_secrets_from_openbao: true`, so each start first waits up to 120 seconds in
`reviewer-secrets-ready.service`. That unit then fails, and the start fails on the dependency, which
`Restart=on-failure` does not retry (as in "Cold boot with OpenBao" above). The grep above matches
nothing in that case: read `journalctl -b -u openbao-agent -u reviewer-secrets-ready` instead. Only
with the flag off, or when a source disappears between the readiness check and credential setup,
does the start reach `LoadCredential=` and fail before `ExecStartPre=` with `status=243/CREDENTIALS`
and `Failed to set up credentials: Protocol error`, which `Restart=on-failure` retries after the
unit's `RestartSec=`. Both cases fail closed, and the fix is the same repair at the source. Unlike the
`FAIL <name>` lines, neither names a file: compare `/run/reviewer-secrets/` with the unit's
`LoadCredential=` entries to find the missing source.

**The credential check.** Enforcement is mechanical: the unit's `ExecStartPre=` runs the role's
credential check (`/opt/reviewer/reviewer-credential-check.py`) over the copies systemd projects into
`$CREDENTIALS_DIRECTORY` for that start, which are exactly the bytes the main process reads. Any `FAIL`
fails the start, so it holds on every start, of either version: a converge, `Restart=on-failure`, a
reboot, a rollback (the revert changes only pin values and keeps the template). It prints only `PASS
<name> len=N` or `FAIL <name>`, never a value. The rule: a regular file (no symlink), not empty, at most
one trailing newline, and otherwise printable ASCII only, with no whitespace or control character. That
is 0.3.5's rule for the forge token, and stricter than 0.3.5 for the others: 0.3.5 accepts spaces in
`webhook_secret` (they are valid HMAC material) and its router reader strips surrounding whitespace. The
guard holds all three to the strict rule on purpose, so a value that starts 0.3.5 cleanly but that 0.3.4
might mishandle never starts either. A clean 0.3.5 journal is not evidence about the current files
(0.3.5 reads the router key per request, an instance that dies early logs no refusal, and the agent may
re-render), and 0.3.4 can leak a malformed value in a header error (what reviewer #62 fixed). As a
pre-flight, before step 1's window and after any repair, run the same check by hand over the rendered
files. `LoadCredential=` follows a symlink at the source path and projects the target as a regular file,
so the start guard never sees a symlink; it still checks the target's bytes. A source symlink is
refused before that instead: by `reviewer-secrets-ready.service` on every start with the OpenBao flag
(both hosts), by the converge's regular-file assert, and by this hand pre-flight over
`/run/reviewer-secrets/*`, which lstats the source. A non-zero exit marks the host failed; the output
names files and lengths only:

```bash
# From ansible/ on the controller, with the pin PR's branch (or main) checked out. It copies the role's
# check to each host and runs it there, so it works before the converge has installed it.
ansible reviewers -b -m ansible.builtin.script -a 'executable=/usr/bin/python3 \
  roles/pr_reviewer/files/reviewer-credential-check.py \
  /run/reviewer-secrets/gitea_pat /run/reviewer-secrets/router_key /run/reviewer-secrets/webhook_secret'
# On a host where the role has installed it:
sudo /usr/bin/python3 -I /opt/reviewer/reviewer-credential-check.py \
  /run/reviewer-secrets/gitea_pat /run/reviewer-secrets/router_key /run/reviewer-secrets/webhook_secret
```

Any `FAIL` means that file is fixed at its source, re-rendered and proven as above before anything
starts on that host. Both hosts' seats are router seats today; a `claude-cli` seat added later brings
its own `oauth-token` file (seeded by hand, never from OpenBao), which must join both the unit's
credentials and this list. A start the guard refuses is retried by `Restart=on-failure` every 10 s, one
`FAIL` line each, until the unit is stopped: on the credential path, hold it first (above).

**Hold and release an instance.** `systemctl stop` or `mask` alone does not keep this unit down. The
role installs it as a regular file at `/etc/systemd/system/reviewer.service`, so `systemctl mask` fails
(`Failed to mask unit: File /etc/systemd/system/reviewer.service already exists.`, as for the units at
the top of this runbook) and the unit stays enabled, so a reboot starts it again; a converge rewrites
the unit file, enables it and starts it ("Install the packaged reviewer unit", then "Enable and start
the packaged reviewer"). The hold, as root on that host (it moves the file only from a regular file and
never over an earlier `.held`, so running it twice cannot replace the saved unit with the mask):

```bash
u=/etc/systemd/system/reviewer.service held=/etc/reviewer/reviewer.service.held
if test -f "$u" && test ! -L "$u" && test -d /etc/reviewer && test ! -e "$held"; then
  # reset-failed: "not loaded" here means the unit had not failed.
  systemctl disable --now reviewer && { systemctl reset-failed reviewer 2>/dev/null || :; } \
    && test "$(systemctl is-active reviewer)" = inactive \
    && mv "$u" "$held" && systemctl daemon-reload && systemctl mask reviewer \
    || echo "not held: if reviewer is not inactive, run systemctl stop reviewer, then this block again"
else
  echo "not moved: $u is not a regular file, /etc/reviewer is missing, or $held exists"
fi
systemctl is-enabled reviewer   # must print: masked
systemctl is-active reviewer    # must print: inactive
```

Checked on systemd 255 (Ubuntu 24.04): `disable --now` also stops a start that `Restart=on-failure` is
retrying, and the pending retry never fires; `mask` then warns `Unit reviewer.service does not exist,
proceeding anyway.` on stderr and succeeds; the masked unit refuses `start`, `restart` and `enable`, and
stays down across a reboot and `isolate multi-user.target`. `is-enabled` exits 1 and `is-active` exits 3
in these states, so compare their output, never their exit status. `reset-failed` turns a unit that
had failed (`is-active` printing `failed`, which the mask alone keeps) into `inactive`; a unit that had
not failed is already unloaded after `disable --now`, so there it reports `not loaded`, which is
expected. If the block stops after the move (`$held` exists and `is-enabled` is not `masked`), finish
the hold by hand with `systemctl daemon-reload && systemctl mask reviewer` and the two checks. A regular
unit file back at `$u` while `$held` exists means a converge ran during a hold: treat the hold as
broken (the unit may have started; read `is-active` and the journal, and settle again from the start),
and remove the stale `$held` before the next hold. A converge ends the hold silently:
Ansible's template writes the unit file by rename, which replaces the mask's symlink with a regular file
that `systemctl start` runs at once, even without a `daemon-reload`.

During a hold, run no converge of any kind: `ailab-fleet-converge` stays suspended and nobody converges
by hand, either host. When the hold starts, and again before the release, confirm the suspension as in
"Suspend the scheduled converge first" (`schtasks.exe /Query /TN ailab-fleet-converge /V /FO LIST`
shows `Status: Disabled`). Release only after every outstanding POST is settled (below) and the
credential check passes as a pre-flight on both hosts (the closing converge may start or restart
either):

```bash
u=/etc/systemd/system/reviewer.service held=/etc/reviewer/reviewer.service.held
if test -f "$held" && test ! -L "$held" && test ! -f "$u"; then
  systemctl unmask reviewer && mv "$held" "$u" && systemctl daemon-reload
else
  echo "not restored: $held is not a regular file, or a unit file is already at $u"
fi
systemctl is-enabled reviewer   # must print: disabled
```

Unmask first: a file copied back with `cp` before the unmask goes through the symlink into `/dev/null`,
and the unmask then leaves no unit file at all. The released unit is disabled: then run the converge the
path in hand authorizes (it enables and starts the unit), never a plain `start` and never an unplanned
converge.

**If an instance cannot run** for a reason other than a credential refusal (which is repaired as above,
never rolled back), it cannot answer `reviewer_pause`, and a revert PR cannot get both bots' approvals.
Then, with the scheduled converge still suspended: hold the failed instance (above), and drain the other
instance as in step 3.

**Settle every outstanding POST before any replacement start** on that host, credential-repair restarts
included. List every PR the instance claimed since the last verified drain, across all its process
starts (its journal since that drain, and the claim tags carrying its instance name in the coordination
repository), with the head it originally claimed, and read each PR's publication rights with
`coord-state` (below). A right with `pubfin` or `pubvoid` is final. A POST the forge received can land
late, and the recovery may start 0.3.4, which has no `coord-lost` stop, so every other right settles
only on one of these, as the reviewer's evidence rule requires (its
`docs/decisions/0003-evidence-only-resolution-of-unanswered-posts.md`, and the table under "Resolving an
ambiguous PR" in its `docs/operations.md`):

- (a) **Landed**, for any right: a submitted review (any state but `PENDING`: `APPROVED`, `COMMENTED`,
  `CHANGES_REQUESTED` or `DISMISSED`) on that PR by that kind's bot account, matching both its login and
  its numeric user id, whose last marker line is `<!-- review-bot:v1 persona=<id> head=<sha>
  verdict=<v> -->` with that kind's persona id (`r-c857d09d` for claude, `r-57de4cf4` for codex) and
  exactly the full 40-character claimed head. A PENDING review is never evidence: Gitea builds the
  inline comments into the bot's PENDING review while the original POST is still running. Bare
  `requeue --force` applies exactly this check itself and writes `pubfin`; a reading by hand is only a
  cross-check.
- (b) **Never sent**, only for a right with no `pubsent` tag (the reviewer writes it before every POST)
  whose owner is held, so nothing can send it any more: `requeue --force --owner-stopped <instance>`
  writes `pubvoid`. (b) never applies with known or suspected tag loss: `coord-lost` or `forge-fault`
  for that PR, or any earlier `coord-state` or journal reading that showed a `pubsent` for that right;
  such a right settles only by (a) or (c). No journal line widens (b): `review.answered` is the model's
  answer, not the forge's,
  and `review.failed` carries a free-text error that the reviewer's documentation does not define as
  never sent. A right with `pubsent` but no final tag settles only by (a) or (c), whatever the journal
  shows.
- (c) **Attested forge restart**, for a sent right with no landed review: the Gitea pod started later
  than the right's `pubsent` time, the held process's last journal line and the unit's stop, with a
  margin for clock skew. Only after that restart has completed, a fresh `coord-state` and the landing
  check (a); if (a) still finds nothing, `requeue --force --owner-stopped <instance> --forge-restarted`
  writes `pubvoid`.

`<instance>` is the instance name in the claim tags, `instance.name` in that host's
`/etc/reviewer/config.toml`; the block below reads it from there rather than having it typed.

**The CLI while held.** The MCP endpoint (`pr_requeue`) is down with the unit, and the credential copies
under `/run/credentials/reviewer.service/` that the configuration names are gone once the unit stops.
Run the CLI as in "Export coordination while stopped" below: the held unit's own installed wheel, and a
protected temporary configuration pointing at the host-local render paths (each credential's
`LoadCredential=` name is its render file's name, so the path rewrite is exact). As root on that host,
define the wrapper once. Every call re-checks the hold, the wheel and the rendered files, each with an
explicit stop (never `set -e`, which bash ignores inside a function called from `||`, `&&` or `if`),
runs in a subshell (a failed check prints why, returns 1 and leaves your shell open) and removes its
temporary directory:

```bash
held_cli() (
  umask 077
  fail() { echo "held_cli: $*" >&2; exit 1; }
  held=/etc/reviewer/reviewer.service.held
  test "$(systemctl is-enabled reviewer)" = masked || fail "reviewer is not masked"
  test "$(systemctl is-active reviewer)" = inactive || fail "reviewer is not inactive"
  V=$(sed -n 's|^ExecStart=\(/opt/reviewer/[0-9a-f]\{64\}\)/bin/reviewer serve .*|\1|p' "$held")
  test -n "$V" && test -x "$V/bin/reviewer" || fail "no installed wheel named in $held"
  D=$(mktemp -d /run/reviewer-cli.XXXXXX) || fail "no temporary directory"
  trap 'rm -rf -- "$D"' EXIT
  sed -e 's|/run/credentials/reviewer.service/|/run/reviewer-secrets/|g' /etc/reviewer/config.toml \
    > "$D/config.toml" || fail "cannot copy the configuration"
  ! grep -q /run/credentials/ "$D/config.toml" || fail "a credential path was not rewritten"
  files=$(sed -n 's/^[a-z_]*_file = "\(.*\)"$/\1/p' "$D/config.toml")
  test -n "$files" || fail "no credential file in the configuration"
  for f in $files; do test -s "$f" || fail "$f is missing or empty"; done
  "$V/bin/reviewer" --version >&2 || fail "the installed wheel does not run"
  "$V/bin/reviewer" "$@" -c "$D/config.toml"
)
INSTANCE=$(python3 -I -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["instance"]["name"])' \
  /etc/reviewer/config.toml)
held_cli coord-state gitea "${REPO:?}" "${PR:?}"
```

`--force` acts on every unresolved right of the PR at once, so the evidence must hold for every right it
can touch. Per PR, in this order, with a fresh `coord-state` before each step, and stopping as soon as
`coord-state` shows no unresolved right:

1. Always first, (a): `held_cli requeue gitea "$REPO" "$PR" --force`. It finishes landed rights on the
   CLI's own evidence check and refuses for anything else.
2. (b), only if every right still unresolved has no `pubsent` and none has a known or suspected tag
   loss (above): `held_cli requeue gitea "$REPO" "$PR" --force --owner-stopped "$INSTANCE"`.
3. (c), only if the attested forge restart is later than the `pubsent` time of every right still
   unresolved: `held_cli requeue gitea "$REPO" "$PR" --force --owner-stopped "$INSTANCE" --forge-restarted`.

The requeue needs only the forge token (it never opens the webhook secret or the router key), so on the
credential path the repaired token comes first. It refuses with `refused: <detail>` on stderr and exit
2; earlier writes may already have landed. After a refusal, read a fresh `coord-state` and the raw
refs: if nothing is unresolved, the PR counts as settled; if something is, it stays unsettled and the
persona stays held. A requeue that resolves exits 0 and ends with `operator right pub<G> finished: the
PR is open for <kind>`: require both for every requeue that resolved rights, and, for every listed PR
whether or not a requeue ran, a fresh `coord-state` with no unresolved right before the release.

Until every PR is settled, the persona stays held. Then, for a non-credential failure only (the
credential path ends as above, never with a revert), run the credential check as a pre-flight on both
hosts, release the hold (above), and converge both from main
with only the pin values reverted (a checkout of the revert's branch), never from the commit before the
pin: the start guard must be in the template that starts 0.3.4. Once both verify as in step 5 for that
version, get the normal approvals for the revert PR and merge it, so main matches the hosts, before step
7; the scheduled converge stays suspended until then.

#### Window conditions (DECISION E, 2026-12-20)

Use this order with the detailed procedures below. The decision record is
`/workspace/archive/fable-reviews/real-window-gonogo-20261220-ALIGNED.md`.
Conditional GO applied to **0.3.0 only**. It rejected the first 0.3.1 candidate (reviewer #40), which accepted any missing page during draft churn and could hide an objection, duplicate a POST or credit a landing to the wrong publication right. The released 0.3.1 replaced that fix (reviewer #43: a one-page list is read twice; multi-page gaps still refuse); see "Upgrading the packaged reviewer".

**A. Obtain the owner decisions (10) and set the rollback clock (9).** Before scheduling,
record the slot, staffed abort authority, decision deadline and owner acceptance of
[reviewer #39](https://git.chifor.me/cchifor/reviewer/issues/39), durable verdicts
and Forge replay. Reserve **≥45 minutes** inside the freeze for reversal and audit.
The 7m21s in `/workspace/archive/reviewer-5a-evidence-20261219/OWNER-RECORD.md`
covered 15 lab PRs and one 103s Forge replay. Increase the reserve for exposed
heads, dismissals, Forge parts/integration, capacity, faults and owner review.
Record end UTC minus reserve as the latest abort time. Recalculate before each
step and as exposure grows. Abort at the earlier of that time and the owner's
deadline without a signed release. Keep containment in force if recovery runs long.

**Credential preflight.** Legacy Claude key `key_f856495c9b0c` expires at
**2027-01-05T07:48:18Z**. Verify that the entire window, including any
rollback to legacy, will finish before then. Otherwise the owner must
renew the credential first and recheck the plan before scheduling.

[ailab #2526](https://git.chifor.me/cchifor/ailab/pulls/2526) merged at
`3b2ec59b`. Verify it is included in staged main. Pin that main for rollback.
Prepare two separately reviewed PR heads against main, HOLD on the pin and
CUT including HOLD plus the approval switch. Keep both under verified
`no-automerge`. Record both PRs, full head SHAs, green CI contexts and both
bots' official APPROVED reviews at **each exact SHA** in the change ledger
before use. Recheck all of these before each deployment and before landing.
Any head movement invalidates the record.

**Obtain both CUT approvals before entering HOLD.** HOLD turns official
approvals off. Missing either approval means the window does not start.
Alternative approval path and owner authorization **UNSET — BLOCKED**.
Advance review of CUT grants no permission to deploy it before F.

**First activation is HOLD** with the YAML boolean
`pr_reviewer_review_approve: false` on both
hosts (1). The switch defaults to true. Require poll intake, all eleven repos,
empty reservations, `pr_reviewer_legacy_removed: false` and policy merges off.
Keep legacy installed and recoverable. Preserve the staged pin for rollback.
HOLD comments still give durable marker credit and existing approvals may suffice.

**B. Prove both spending caps before freezing (3).** **Blocked** pending
[the exposure ledger, shared-failure decision and window-day drills](reviewer-cap-evidence.md).
The [router key API](llm-router.md#restore-shared-api-key-usage-cards-2026-11-06)
and [Relay worker budgets](llm-router-worker-budgets-rollout.md) provide
no enforced spending limit for these ordinary keys. Require that **both
reviewers + owner explicitly accept the router common mode (condition revision)**.
Subscription balances are incomplete and refreshed opportunistically.
Use the evidence guide's signed revision. Both caps depend on the journal.
Source 1 checks packaged replies only while ready or draining. Source 2
checks legacy replies through drain. Neither has independent observations
during packaged startup or stopped intervals. On the day, prove subscription-only
isolation at the provider with no paid fallback, payable credits or overage.
Require owner approval for **up to 100 points of every reachable plan bucket**
per cycle even for entirely unobserved work. Neither cap limits quota
points. Record `llm_router_account_limit_used_percent` per serving account
at baseline, each phase and the end as an advisory tripwire.

**C–D single-cap interval (round 1, item 10).** Source 2
(`cap_watch_prom.py`, route-level Prometheus) is the only spending cap on
the legacy drain. Keep the legacy stop and drain checks in force. Source 1
(`cap_watch.py`) arms only the two packaged keys before freeze entry and
keeps one cumulative request and token allowance per key through E–G,
including HOLD, CUT and handoff. Neither legacy key is armed in Source 1.
The operator must ask Codex and Fable in the narrow fix-check whether they
approve this single-cap interval. Record **both reviewers' written approvals
before the window**. A missing approval blocks freeze entry.

Obtain the owner's separate **advance authorization for parallel key
revocation** and a named credential holder and alternate. DELETE is
irreversible. Reissue is an owner credential action. PATCH cannot disable
a key because empty routes are rejected. No disable path exists today.
Follow the evidence guide for revocation and open-call containment.

Assign named primary and alternate operators in the ledger. Use **separate
machines** for the key watcher, Prometheus watcher and backup stop console,
each with independent power, access and working forwards as needed. Staff
the backup continuously. It monitors both heartbeat streams. Each watcher
machine supervises the backup deadman for the other watcher. The credential
holder works in parallel with the host stop. Require an independent recovery
console and a clean pinned stop checkout. Test audible bells on every console.
Disallow sleep. Loss of a console, alarm, operator or link is a trip.

Run from the checkout root in Bash with Python 3.11+, `set -euo pipefail`,
`set +x`, `umask 077` and an absolute private `ESCROW` per machine.
Use the protected launcher to inject `ROUTER_ADMIN_TOKEN` for journal
reads on both machines and key usage on the first, `REVIEWER_READ_TOKEN`
for both status feeds (OpenBao `af/reviewers/ops-api` ops-read, verify
digest) and `GITEA_TOKEN` only for the eleven-target audit. Keep each
forward in a separate terminal. Verify SSH destinations and loopback
bindings. These are **production** endpoints. Use only the isolated
equivalents during lab proofs.

```bash
W=scripts/reviewer-window
K1=key_c19cc30b15eb
K2=key_aaf98a32f70f
PLAN="$ESCROW/plan.json"
# Both watcher machines
kubectl --context admin@ai -n llm-router port-forward deploy/llm-router 8787:8787
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18478:127.0.0.1:8478 "$REVIEWER_1"
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:28478:127.0.0.1:8478 "$REVIEWER_2"
# Prometheus machine only, for the legacy node_exporter textfiles
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:19100:127.0.0.1:9100 "$REVIEWER_1"
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:29100:127.0.0.1:9100 "$REVIEWER_2"
# Prometheus machine only
kubectl --context admin@ai -n monitoring port-forward svc/kube-prometheus-stack-prometheus 9090:9090
```

Build and sign the same plan on both machines. Replace the illustrative
account lists with **every eligible account** from the verified route
configuration including fallback. Compare the host and key IDs with
inventory, protected provisioning records, actual host traffic, router
grants, expiry and journal. Verify `key` is the packaged ID for HOLD and
CUT. Source 2 also reads the `legacy_key` journal to reconcile the drain
against the same route. Reject drift, swapped bindings, other consumers
of any key or unverified production mappings.

```json
{
  "reviewer-1": {"key":"key_c19cc30b15eb","legacy_key":"key_f856495c9b0c","route":"pool-claude","accounts":["claude","claude-2"]},
  "reviewer-2": {"key":"key_aaf98a32f70f","legacy_key":"key_4fdbe2b833fe","route":"pool-codex","accounts":["codex","codex-2"]}
}
```

Follow the [evidence guide](reviewer-cap-evidence.md) in full. Record
owner-approved positive cumulative REQUESTS and TOKENS per packaged key and
PROM_ATTEMPTS, PROM_TOKENS and PROM_REQUESTS across the freeze, WINDOW_END
and rollback reserve. Run the item-5 journal preflight today and again
before arming. For K1 and K2 record the 30-day usage and require
`journalSince <= baseline_ms` at arming and on every read. Fix each
baseline at the router's initial `since + 2592000000` in milliseconds.
Refuse to arm or TRIP on missing coverage or pruning past that instant.
A zero-request key can have null `firstAt` and `lastAt`. Verify both exposure
bounds, quiet interval, coverage and clock alignment. Run the live proofs,
normal-mode low limits, loss, mid-play, legacy, parallel kill and console
drills **only in the isolated
lab rebuilt on window day**. Require completed evidence before authorization.

Require both additional proofs in the isolated lab and attach the results
to the ledger. Missing evidence blocks the freeze.

* **E.** A router retry, an upstream failure and multiple multipart calls
  per counted review must each abort in separate runs. Measure the
  calls-to-reviews ratio per host, phase and job. Require the owner's
  signed acceptance of the ratios and this strict abort behavior.
* **F.** The journal is a hard dependency of both caps. Its 500-row page
  requires **1 ≤ REQUESTS < 500 per packaged key** for the freeze. Keep
  each legacy drain below 500 calls too. Prove both watchers trip on
  packaged journal loss, anchor eviction and a full page after an empty
  baseline with other counters healthy. Repeat for Source 2's legacy journals.

**Production stop card.** On each stop machine check the pin, inventory
digest, resolved hosts, SSH identity and read-only privilege escalation.
Run the first command before arming and require exactly reviewer-1 and
reviewer-2. Keep the second ready for an actual stop.

```bash
(cd ansible && ansible-playbook -i ../inventory/hosts.yml reviewers.yml -t reviewbot -e pr_reviewer_mode=off --list-hosts)
(cd ansible && ansible-playbook -i ../inventory/hosts.yml reviewers.yml -t reviewbot -e pr_reviewer_mode=off)
```

| Phase | Primary stop holder | Independent backup |
|---|---|---|
| A–B preparation and drills | Key operator | Backup stop operator |
| C–D freeze, drain and export | Prometheus operator | Backup stop operator |
| E–F HOLD and CUT publishing | Key operator | Backup stop operator |
| F stopped transition | Prometheus operator | Backup stop operator |
| G release through final drain | Key operator | Backup stop operator |
| H containment and recovery | Prometheus operator | Backup stop operator |

Acknowledge every handoff before standing down. Either watcher operator
acts immediately on TRIP or monitoring loss. Announce launch. The backup
takes over after **5 s** without confirmation. Launch within **10 s**
and verify containment within **60 s**, measured from the trip or missed
heartbeat deadline. In parallel revoke the affected pair of keys under
the recorded phase-specific authorization. If blocked by a play or lock,
escalate and invoke the drilled console path immediately. Check both recaps, publishers and
timers stopped and disabled or absent, PID 0, ports 8477/8478 quiet,
no pending restart and open calls accounted for. Maintain the freeze
and follow H on any failure.

**C. Freeze, audit and drain (2, 4, 5).** Arm **before freeze entry**.
Arrange an idle starting instant on all four keys with zero in flight, settled
legacy textfiles and two unchanged scrapes. Legacy can still serve queued
work after arming. From separate watcher machines start both commands
with fresh paths. Never restart or rebaseline. On **each** watcher machine
create fresh controls and have the owner mount a separate, initially empty
handoff directory read-only at `controls/owner`. Verify the watcher operators
cannot write there. Bind it to this window and its signed plan. Reject
stale evidence or loss of the mount. Each operator records the same ordered
markers locally. Wait for **both** phase heartbeats before advancing.

```bash
# On each, before mounting the owner's handoff directory
mkdir -m 700 "$ESCROW/controls" "$ESCROW/controls/owner"
# Key machine, after mount verification
python3 "$W/cap_watch.py" --plan "$PLAN" --keys "$K1" "$K2" \
  --requests "$REQUESTS" --tokens "$TOKENS" --window-end "$WINDOW_END" \
  --controls "$ESCROW/controls" | tee "$ESCROW/keys.log"
# Prometheus machine
python3 "$W/cap_watch_prom.py" --plan "$PLAN" --attempts "$PROM_ATTEMPTS" --tokens "$PROM_TOKENS" \
  --requests "$PROM_REQUESTS" --finish-file "$ESCROW/controls/finish" | tee "$ESCROW/prom.log"
```

On the independent backup console follow each **new** log over a separate
read-only SSH connection (verified simple absolute paths, one terminal
each). Keep stderr directly on an audible terminal on every machine.
Never pipe stderr through tee. Each deadman acknowledges only validated
beats and an ordered final handoff.

```bash
# Backup machine
ssh -n "$KEY_MACHINE" "tail -n 0 -F -- '$KEY_LOG'" | python3 "$W/cap_deadman.py" keys | tee "$ESCROW/keys.ack"
ssh -n "$PROM_MACHINE" "tail -n 0 -F -- '$PROM_LOG'" | python3 "$W/cap_deadman.py" prom | tee "$ESCROW/prom.ack"
# Prometheus machine, separate terminal. KEY_ACK is the absolute backup path to keys.ack.
ssh -n "$BACKUP_MACHINE" "tail -n 0 -F -- '$KEY_ACK'" | python3 "$W/cap_deadman.py" keys --supervise
# Key machine, separate terminal. PROM_ACK is the absolute backup path to prom.ack.
ssh -n "$BACKUP_MACHINE" "tail -n 0 -F -- '$PROM_ACK'" | python3 "$W/cap_deadman.py" prom --supervise
```

Start the supervisors during legacy monitoring. They check the original
timestamps and phase sequence in the backup ACKs. No second timeout is
added. Require both ARMED, fresh heartbeats on both consoles and the
backup, both VERIFIED streams, and recorded baselines and limits before
entering the freeze. Keep both supervisors staffed through their FINAL
bells. Any missing ACK, deadman or supervisor is a trip. The key
poll sleeps 3 s. `window_api.py` has a 10 s socket timeout and the watcher's
daemon worker enforces a tighter 9 s total deadline across status, journal
and usage, including trickling responses. Prometheus sleeps 5 s with
12 s total and 45 s maximum scrape age. A continuous 45 s without
reconciliation, including open calls, trips Prometheus. Treat silence by 11 s (keys)
or 14 s (Prometheus), stale beats, blocked tee, HUP, suspend, unexpected
exit or alarm loss exactly like TRIP. The packaged key and route allowances
stay cumulative through C–G. Only the route allowance covers legacy traffic.
Never remove a marker or advance twice without the corresponding heartbeat
or DRAINED.

Enforce an independent Gitea merge freeze across **all eleven** targets,
including manual, admin, queued and bot merges. Record enforcement and check
the merge log throughout. Keep changes frozen except the specified controls,
cleanup and vetoes. Begin “Freeze, drain and archive” step 1. Verify and
record scheduled convergence suspended for **both** reviewer-1 and reviewer-2,
the fleet lock free and no run in flight. Exclude every other path that could
apply main to either host. Recheck before each play. Keep suspension across
scheduled runs until G or H permits release. Leave both inventory PRs
unmerged. Complete steps 1–3, capturing the
following snapshot during step 1. Use the
owner-verified v2 `policy.json` from coordination main in escrow: on dev-operator,
`~/escrow/reviewer-policy/policy.json`, which step 5 of "A decided change of
`policy.json`" (below) keeps with a `NOTE` of its blob and commit. It is the
`$ESCROW/policy.json` of the commands here. In a separate
private output directory per pass, run

```bash
baseline=/workspace/archive/reviewer-cutover-audit-20261219/audit-20261219T200856Z.json
window_audit() {
  python3 "$W/audit.py" "$ESCROW/$1" --policy "$ESCROW/policy.json" --diff "$2"
}
freeze=$(window_audit freeze "$baseline")
jq '{first_sweep,diff}' "$freeze"
jq '.prs[] | select(.hidden_drafts > 0 or (.pending | length) > 0)' "$freeze"
```

Reconcile every addition, disappearance and changed field against **50 open / 3
prospective** (repository-template #35 ready, ailab #2519 and #2520 pending CI).
Old snapshots lack the full ledger. The new JSON records each CI context and
its state in `ci_by_context`. Compare this field between new snapshots even
when the count and aggregate stay the same. Use both authenticated histories
to verify every head, base, label, rename, bot ID, marker, approval,
objection, guard, grant, independent owner consent, CI context and protection
count. The candidate screen's `approvals` block is advisory: the engine merges
without official approvals, so the engine-eligible set is every PR with **no
block, or `approvals` as its only block**. Split that set when you agree it with
the owner: where the branch protection sets `required_approvals` (specpulse,
platform), an `approvals`-only PR is attempted and refused server-side, while the
rest will merge. The screen cannot prove snapshot bindings or server protection. Review excluded PRs too. A positive
raw `x-total-count` minus visible rows is a suspected hidden draft even if some
pages are visible. Hold every gap or PENDING. Have the author submit or delete,
then re-read all pages as both bots and repeat the audit until clear. Abort on
unexplained changes, incomplete data or unresolved drafts.

Require **zero in-flight legacy calls** on each host before archiving. Cross-check
jobs, journals, pending deliveries, both legacy key usage views (`.usage.open == 0`)
and stopped services. Complete steps 4–6 including off-host verification and
restore checks. Run `pre=$(window_audit pre "$freeze")` with writers stopped.
Reconcile all changes and preserve this pre-activation ledger and its checksums.

**D. Review the stopped export diff (5).** Follow “Export coordination while
stopped” only through dry run on both hosts. Independently write the expected
per-kind plans from the ledger, journals, DB and refs. On each host with the
same verified copy and CLI function, run

```bash
reviewer_cli export-coord gitea --db "$DB" > "$D/plan"
diff -u "$D/expected" "$D/plan"
```

Escrow both outputs and the review decision. **Abort before either apply** on
any mismatch, unproven skip or blocked right. Only after both pass, apply and
verify as below. Keep publishers stopped until all rights reconcile.

**E. Start HOLD and verify policy (1, 3, 4, 7).** Before HOLD only, initialize
the incident ledger once for the entire window.

```bash
python3 "$W/attention_watch.py" "$ESCROW/attention.sqlite" --init
```

Initialization refuses an existing file. Reuse this ledger for restarts, CUT
and release checks. If it goes missing, abort and recover the original ledger.

Recheck A against the ledger, including the already approved CUT head.
Leave both caps running. Set `PHASE=hold` for first activation. On both
watcher machines immediately before the two-host converge in “Activate, validate
and enable merges” step 1, signal startup. Require the corresponding
`.start` heartbeat before starting either publisher.

```bash
touch "$ESCROW/controls/$PHASE.start"
```

As soon as both fresh services respond, verify both tunnel identities
and signal readiness on both machines. The key watcher must see ready
within 180 s of start. Only the seat reply count restarts from zero.
All metered calls since the previous drain must reconcile.

```bash
touch "$ESCROW/controls/$PHASE.ready"
python3 "$W/attention_watch.py" "$ESCROW/attention.sqlite" | tee "$ESCROW/$PHASE.attention.log"
```

Require both status feeds checked, both seat counts reconciled from zero and
continuous healthy polls. During startup the router caps already apply. Run
step 2 below. For HOLD verify rendered `approve = false` on both with
`(cd ansible && ansible reviewers -b -m command -a 'grep -Fx "approve = false" /etc/reviewer/config.toml')`.
For CUT substitute `approve = true`.

**After every HOLD, CUT and release converge**, require both hosts' canonical
policy digests to equal the expected digest rendered from the exact deployed
commit. Record the SHA and all three hashes. Bind both inputs in the ledger.

- From a clean checkout of that inventory SHA independently render
  `config.toml.j2` for each host with its own Ansible inventory and role
  defaults. Compare each full render with that host's installed TOML after
  parsing with Python `tomllib` and hashing sorted compact JSON. Check the
  phase's `review.approve` boolean explicitly. Host names and seats differ.
- Merge policy lives in the separate coordination repository. Pin the owner
  commit selected by the reviewed configuration and extract its root
  `policy.json` into escrow independently of both hosts. Verify the configured
  coordination main still points there. For G pin the authorized enable commit
  and require true in the filter below. As root on **each** host use the
  pinned CLI with its own rendered config and running systemd credential paths.

```bash
set -euo pipefail
/opt/reviewer/"${SHA:?}"/bin/reviewer policy gitea -c /etc/reviewer/config.toml |
  jq -ecS 'select(.v == 2 and .automerge == false and .multipart_default == true
                   and .multipart_strict_repos == ["cchifor/forge"])' | sha256sum
# Workstation
jq -cS . "$ESCROW/policy.json" | sha256sum
```

Require matching epoch, exact digest, **merges OFF through F** and successful fresh
discovery on both hosts. A missing result or mismatch is an immediate abort.

**F. Prove five controls, delivery and CUT (1, 4, 6, 11).** Run the three
labelled controls in step 3 below. Add two distinct fresh controls.

- For #39 pause both instances, open a labelled PR with only a third party's
  private pending review, confirm the audit gap, then resume. Require a skip
  with zero sends on that head, a persistent named #39 alert and verified
  delivery of `ReviewerCandidateOrForgeError` to the on-call receiver. Record
  receipt and resolution times. The aggregate warning has no PR labels.
  The watcher reads `POST /api/v1/tools/reviewer_attention` with `{}` and
  `GET /api/v1/status` because 0.3.0 omits `forge-error` from attention.
  No Loki ruler is available. Have the author remove the draft, confirm the
  gap closes, then require successful re-polling and the normal final pair.
- Keep a separate clean, mergeable, green PR under `no-automerge`. Secure two
  independent official approvals if needed. Prove it otherwise qualifies, and
  verify the veto holds through the first enabled sweep.

For **each** head compare actual coverage to an independent Git plan, including
both rename sides, ordered parts and integration input on multipart work.
Compare the concatenated strict payload with the raw Forge patch using
`cmp "$RAW" "$REASSEMBLED"` and record both byte counts and hashes. Verify
one final **per kind per head** with correct coverage/base/commit and HOLD
comments, then two successful unchanged polls with no extra sends or model calls.
Reconcile both histories, coordination and router usage. Any deviation aborts.

For every incident check the journal, histories and successful recovery. Record
the evidence per ID, retaining the same SQLite file across runs. Use
`python3 "$W/attention_watch.py" "$ESCROW/attention.sqlite" --account "$ID" --note "$EVIDENCE"`.
Exit 1 means outstanding rows, 2 means refusal or failed polling. Require
`python3 "$W/attention_watch.py" "$ESCROW/attention.sqlite" --once` to exit 0
before release. Keep monitoring and repeating the draft audit after cutover.

Only after HOLD validation, with merges still frozen, pause both, drain all
jobs and router calls, then on both run `touch "$ESCROW/controls/hold.drained"`.
Require DRAINED hold.drained, then stopped heartbeats. Keep both caps armed.
Preserve final counters, reconcile sends and close the attention poller
after a clean poll. Stop both
packaged services with the fleet off play below and verify containment.
Record a separate owner CUT decision and reverify the pre-HOLD approvals,
unchanged heads, green CI and scheduler suspension. Repeat E with the
separately reviewed CUT revision, `PHASE=cut`,
the original cumulative allowances and `pr_reviewer_review_approve: true`.
Verify rendered true and policy false. Repeat F on **fresh controlled heads**,
requiring official approvals for clean eligible finals and comments for findings.
HOLD comments are never upgraded by this switch. Recheck all earlier IDs.

**G. Release gates (4, 5, 10, 11).** Run `post=$(window_audit post "$pre")`,
repeat the pending/gap query and reconcile every skip, changed head, final,
approval, objection and possible send. Require healthy watchers, proven alert
delivery and actual spend recorded per key (probes, requests, failures, retries,
tokens, available costs and remaining budget) before owner sign-off. Cross-check
router usage and trajectories. Unknown spend blocks release. Repeat step 4
below immediately before enabling merges. The owner must explicitly accept
or veto **each** prospective merge, including pending CI. Verify vetoes on all
except one designated ready head outside ailab. Keep the green control and
both inventory PRs labelled. Perform the following in order.

1. **No inventory merge until the owner actually enables automerge** in
   step 5. Record the enable commit and verify both readers see true. Release
   only the designated head, observe one full sweep on both hosts and repeat
   the audit. Keep ailab main pinned through this check.
2. With owner release, pause and drain both reviewers. Recheck A and branch
   protection. Release only the CUT veto and have the owner merge the
   reviewed CUT PR at its recorded head. It includes HOLD. Close the HOLD PR
   unmerged. Keep other writers excluded and the scheduler disabled.
3. Verify the resulting **main tree** equals the deployed CUT tree. From
   that clean main revision run a controlled converge on **both** hosts.

   ```bash
   git fetch origin main
   RELEASE_SHA=$(git rev-parse --verify 'origin/main^{commit}')
   deployed_tree=$(git rev-parse --verify "${CUT_SHA:?}^{tree}")
   test "$(git rev-parse --verify "${RELEASE_SHA}^{tree}")" = "$deployed_tree"
   test -z "$(git status --porcelain)"
   git switch --detach "$RELEASE_SHA"
   (cd ansible && ansible-playbook reviewers.yml -t reviewbot)
   ```

4. Require two successful recaps with **changed=0** on each. Any change,
   failure, main movement or mismatch halts handoff. Keep convergence
   suspended, contain and escalate to the owner. Repeat E's digest checks
   with the enabled policy and confirm both remain paused. Fetch again and
   verify main is still `RELEASE_SHA`. Only then re-enable
   `ailab-fleet-converge` and confirm Ready. Check the revision and recaps
   when it next runs.

Keep both caps running through these checks. At owner-authorized handoff to
normal operations verify both still paused and drained and both streams
show `cut.ready`. The owner independently publishes the signed final CUT
decision as `controls/owner/finish.authorized` on both mounts. Operators
verify the signature, window and plan against the ledger. The scripts check
file presence and order only. Wait for both `finish.authorized` heartbeats.
On the key machine `touch "$ESCROW/controls/finish"`. Require final DRAINED
and exit 0, then on the Prometheus machine `touch "$ESCROW/controls/finish"`.
Require both status checks paused with empty jobs, FINAL on fresh
post-drain router and restart scrapes and exit 0. Verify both backup
deadmen and both supervisors rang their FINAL bells and exited 0.
Record final deltas and reconcile spend before resuming. Keep the attention poller running.

**Abort checklist (8).** Throughout A–G, stop on any one of these triggers.

- [ ] any merge before the owner enables automerge;
- [ ] a duplicate or unaccounted send;
- [ ] either cap trips, either watcher is lost or stop coverage lapses;
- [ ] an export mismatch or a blocked state that doesn't recover;
- [ ] a policy digest mismatch;
- [ ] a control off by one final;
- [ ] strict Forge dropping bytes;
- [ ] secret exposure;
- [ ] failed archive verification;
- [ ] overlapping writers;
- [ ] unexpected approvals;
- [ ] lost accounting;
- [ ] insufficient recovery time.

**H. Reverse inside the freeze (9).** On abort maintain or reinstate the merge
freeze and scheduler suspension, stop progression and notify the abort
authority. Leave the inventory PRs **unmerged** and restore legacy from
`REINSTALL_SHA`. If inventory already landed in G, contain as an incident
and require an owner-reviewed revert on main before handoff. For an emergency run
`(cd ansible && ansible-playbook -i ../inventory/hosts.yml reviewers.yml -t reviewbot -e pr_reviewer_mode=off)`
immediately under B's timed stop rule, including the authorized parallel
key kill. Verify both publishers and timers stopped. Treat revoked keys
as unusable. Require owner-controlled replacement, provisioning checks
and separately approved recovery monitoring before any replay.
Preserve both logs and all spend since freeze. Before replay, reconcile any
lost coverage and require owner-approved remaining rollback capacity and
working monitoring. Never clear a trip by rebaselining. Follow “Rollback before
removal or reinstall afterwards” below, preserving evidence and restoring
legacy frozen with merges disabled. Account for all sends and authorized
dismissals. **Before clearing either legacy flag**, apply and verify
`no-automerge` on every packaged-exposed head or record explicit owner
acceptance per full head. Include moved or closed PRs in the disposition.
Markers survive dismissal and legacy credits them. A veto does not prevent
review work. Reserve capacity and spend for Forge repeats. Run
`restored=$(window_audit restored "$pre")` and reconcile against the exposure
ledger before unfreezing legacy review. Still inside the merge freeze, audit
again with `window_audit replay "$restored"` after two successful legacy sweeps.
Recheck drafts, both queues and histories, approvals, objections, vetoes,
expected Forge replay only, zero merges and actual cost. No release on a gap.
Keep scheduled convergence disabled until main's rendered state equals the
restored legacy state on **both** hosts. Compare the effective role, units,
config and merge settings from clean main without overrides against both
hosts. A staged pin or temporary rollback overrides alone do not prove this.
Land a separate reviewed legacy correction if needed, verify the match and
record evidence before enabling the scheduler and checking Ready.
The owner separately authorizes lifting the freeze and resuming legacy merges.

#### Freeze, drain and archive

1. Disable `ailab-fleet-converge` with the scheduler commands above. Verify Disabled,
   then verify the WSL lock is free and the current run is finished. Serialize
   manual converges. Freeze pushes, retargets, labels, approvals, merges, automated
   authors and coordination writes across all repos except controlled window actions.
   Drain pending deliveries. Record open PRs and full heads and bases as both bots.

   **Before stopping either legacy service**, prepare the rollback revision.
   In the clean staged ailab checkout on the workstation, set `ESCROW` to the
   absolute private directory for this window. Run once under the merge freeze.

   ```bash
   set -euo pipefail
   git fetch origin main
   REINSTALL_SHA=$(git rev-parse --verify 'origin/main^{commit}')
   test "$(git rev-parse HEAD)" = "$REINSTALL_SHA"
   test -z "$(git status --porcelain)"
   git grep -e '^pr_reviewer_mode: staged$' "$REINSTALL_SHA" -- ansible/group_vars/reviewers.yml
   (set -C; printf '%s\n' "$REINSTALL_SHA" > "${ESCROW:?}/REINSTALL_SHA")
   ```

   Record the full SHA independently in the change record. Verify it against
   both successful staging recaps and the deployed role, legacy files and
   inventory on both hosts. Confirm the commit is available for offline checkout.
   Abort before shutdown on any discrepancy. Keep this revision fixed.
2. With the freeze in force, let queued work, retries and Forge parts settle on
   **both** hosts. Account for quarantines. Use the read-only jobs check above and
   inspect both journals for reviews, approval upgrades and merge requests. Record
   any existing flags. From `ansible/` set **both** flags fleet-wide. Inhibit alone
   leaves merge sweeps active. Neither flag cancels a request already sent.

   ```bash
   ansible reviewers -b -m command -a 'touch /etc/reviewbot/inhibit /etc/reviewbot/posting-disabled'
   ansible reviewers -b -m command -a 'stat /etc/reviewbot/inhibit /etc/reviewbot/posting-disabled'
   ```

3. Confirm both hosts have no running or posting jobs and no outstanding calls.
   **Discover every legacy timer on both hosts before changing any enablement.**
   A timer can start even a disabled service. From the staged checkout root,
   set `host` to reviewer-1 then reviewer-2 and `target` to its verified `c4`
   SSH destination. Save each host's original timer names, enablement and
   active states in private escrow for rollback, including an empty list.

   ```bash
   set -euo pipefail
   umask 077
   d=${ESCROW:?}/${host:?}
   mkdir -m 700 "$d"
   ssh "${target:?}" 'sudo -n bash -s' < ansible/roles/pr_reviewer/files/legacy-timers.sh > "$d/timers"
   while IFS= read -r timer; do
     ssh -n "$target" sudo -n systemctl show -p Id -p ActiveState -p UnitFileState -p Triggers -- "$timer"
   done < "$d/timers" > "$d/timers.before"
   ```

   Cross-check against `systemctl list-timers --all`, `systemctl list-unit-files --type=timer`
   and `systemctl show reviewbot.service -p TriggeredBy`. Include `reviewbot.timer`,
   **all** `reviewbot-*.timer` units and any other timer that starts reviewbot.
   Resolve unexpected units or indirect triggers before continuing. Once both
   records are complete, stop and disable every listed timer on **both** hosts
   (repeat with the same host and target mapping).

   ```bash
   while IFS= read -r timer; do
     ssh -n "$target" sudo -n systemctl disable --now -- "$timer"
     ssh -n "$target" sudo -n systemctl show -p Id -p ActiveState -p UnitFileState -- "$timer"
   done < "${ESCROW:?}/${host:?}/timers"
   ```

   Require every timer inactive and disabled. In C wait for a fresh legacy
   metrics publication on each host after drain, with every reply reconciled
   to its legacy journal on the Prometheus machine. On both machines
   `touch "$ESCROW/controls/legacy.drained"`. Require the Prometheus
   `legacy.drained` heartbeat and the key watcher's DRAINED legacy.drained
   followed by stopped heartbeats. From here through D
   and between HOLD and CUT, any new request before the next start marker
   trips. Both cumulative caps stay armed. Recheck the drain, then from
   `ansible/` run `ansible-playbook -i ../inventory/hosts.yml reviewers.yml -t reviewbot -e pr_reviewer_mode=off`
   in one batch. Verify both units disabled and inactive with PID 0 on each host,
   ports 8477 and 8478 quiet and no restart timers. **After both bots stop**,
   have the org owner deactivate legacy org hooks 38 and 39 and verify both
   inactive with no pending deliveries. Keep **all** publishers stopped
   through both exports. Both off and packaged repeat the timer stop and
   disablement before stopping reviewbot, even when removal is deferred.
   A legacy restart can turn posting into queued and lose
   evidence. If either restarts, stop and reconstruct possible sends from earlier
   copies, journals and Gitea before continuing.
4. Reconcile the frozen open heads against both job histories and every page of
   authenticated reviews, including private PENDING drafts as each bot. Match login,
   numeric ID, full commit, persona and submitted marker. Account for changes
   since the freeze, contradictory bases, closed heads, retries and merge results.
   Reconcile Forge ready and final records against the frozen chunk snapshots.
   Resolve unfinished chunk sends independently before handoff. No legacy receipt
   imports or database edits. Hold old chunk-only heads for fresh review on a new
   head if the package cannot recognize them.
5. On each host preserve the stopped `/var/lib/reviewbot/state.sqlite`, its
   `-wal`, `-shm` and journal if present, plus redacted journals, **off-host**
   in the protected workstation escrow area. Use the separate directories
   created for each host above and record its kind. Verify file hashes
   on the destination. SQLite does not identify its bot. Then checkpoint the stopped
   source as the legacy service user on **each** host, keeping the original archive.

   ```bash
   set -e
   python3 - <<'PY'
   import sqlite3
   db = sqlite3.connect("file:/var/lib/reviewbot/state.sqlite?mode=rw", uri=True)
   if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
       raise SystemExit("busy database")
   if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
       raise SystemExit("database integrity failure")
   db.close()
   PY
   sha256sum /var/lib/reviewbot/state.sqlite
   ```

   Stop on error. Require absent or empty WAL and rollback journal. The checkpoint
   folds committed WAL bytes into the database. Keep the source unchanged. A
   logical SQLite backup may have a different digest.

6. Archive the checkpointed database **and deployed files** for each host in
   workstation escrow. Include the `/usr/local/lib/reviewbot` tree,
   `/etc/reviewbot` with its config and freeze flags, and under `/etc/systemd/system` the
   `reviewbot.service` unit and its drop-ins. Include every local timer and
   drop-in from the saved `timers` list, including differently named units
   targeting `reviewbot.service`. The helper includes orphaned reviewbot
   drop-ins and nested or hidden override files. It excludes the separate
   credentials. Investigate missing required files, symlinks or special files
   before proceeding.

   From the staged ailab checkout root on the workstation, set `ESCROW` to the
   absolute private escrow directory for this window. Set `host` to reviewer-1
   then reviewer-2 and `target` to its verified `c4` SSH destination. Verify
   Python 3.8+ at `/usr/bin/python3` on both hosts for the manifest helper.
   Use Python 3.8+ on the workstation and GNU tar on all three machines.
   Repeat in a fresh directory per host. The manifest is canonical
   JSON keyed by relative path, with type, mode, numeric UID and GID, and
   SHA-256 for files. Compare it directly with the tar headers and contents
   before recording the two digests. Extraction can change ownership and mode.

   ```bash
   set -euo pipefail
   umask 077
   d=${ESCROW:?}/${host:?}/checkpoint
   mkdir -m 700 "$d"
   helper=$PWD/ansible/roles/pr_reviewer/files/legacy-manifest.py
   timers=$(python3 -c 'import json, shlex, sys
   print(shlex.quote(json.dumps(sys.stdin.read().splitlines())))' < "$d/../timers")
   ssh "${target:?}" "cd / && sudo -n python3 -I - --timers $timers" < "$helper" > "$d/manifest.json"
   python3 -c 'import json, os, sys
   for path in json.load(sys.stdin):
       sys.stdout.buffer.write(os.fsencode(path) + b"\0")' < "$d/manifest.json" |
     ssh "$target" 'sudo -n tar -C / -cf - --no-recursion --null -T -' > "$d/files.tar"
   python3 -I "$helper" --tar "$d/files.tar" | cmp - "$d/manifest.json"
   ssh "$target" 'sudo -n cat /var/lib/reviewbot/state.sqlite' > "$d/state.sqlite"
   (cd "$d" && sha256sum state.sqlite manifest.json > SHA256SUMS && sha256sum -c SHA256SUMS)
   ```

   The helper refuses any unknown entry in `/etc/reviewbot`. On 2026-12-20 both
   hosts held two old configuration backups (`config.json.before-dsh-*` and
   `config.json.pre-carry-off-*`). Move such files, unchanged and without reading
   them into evidence, to a root-only directory outside `/etc/reviewbot` (directory
   `0700`, files kept `root`-owned and at most `0600`), record the move, and rerun.
   Never widen the allowlist to admit them: old backups can hold credentials from
   before the split into separate files. Before the legacy removal step, confirm
   that every credential such a backup could hold has been rotated since its date.
   The owner decides at that step whether the files are destroyed or archived.

   Compare the destination DB digest to the host checkpoint above. Check integrity,
   foreign keys and row counts on a disposable restore. Record both hashes from
   each verified `SHA256SUMS` independently in the change record. Protect the
   escrow copies against modification. The operator verifies off-host custody.
   The role verifies the deployed bytes before removal.

#### Export coordination while stopped

On each host as root, set `SHA` to the approved 0.3.0 wheel digest and `DB` to
a protected read-only copy of that host's checkpointed file. Verify `sha256sum "$DB"`
against the recorded digest before each pass. Use the staged configuration with
the **cutover** reservation and host-local render paths. Systemd credentials exist
only while the unit runs. Never run `serve` or `once` here.

```bash
set -euo pipefail
umask 077
V=/opt/reviewer/${SHA:?}
D=$(mktemp -d /run/reviewer-export.XXXXXX)
sed -e 's|/run/credentials/reviewer.service/|/run/reviewer-secrets/|g' \
    -e 's/^reserved_repos = .*/reserved_repos = []/' \
    /etc/reviewer/config.toml > "$D/config.toml"
reviewer_cli() { "$V/bin/reviewer" "$@" -c "$D/config.toml"; }
reviewer_cli policy gitea
reviewer_cli export-coord gitea --db "${DB:?}"
```

Check kind, host, full allowlist, empty reservations, policy digest, epoch and
disabled merges on both. Compare **both dry runs** with the frozen inventory,
journals, exact coordination refs and forge evidence for every possibly posted head.
Use the release's `docs/operations.md` export and recovery rules.

- Verify terminal outcomes. Prove retries unsent and approve any reset of exhausted
  budgets per head. Investigate every skip. A queued job may hide a previous send
  and needs an authenticated marker. A draft, an empty queue or age proves nothing.
- Check every posting or `ambiguous POST` head, even with a newer landed review.
  One unknown gets a migrated right plus `pubsent`. If all landed, verify the
  finished right and every older marker. Multiple unknowns, unresolved chunk
  publications, invalid owners or contradictory evidence block the transfer.
- After both plans pass, run `reviewer_cli export-coord gitea --db "$DB" --apply`
  **once per kind**, using the same copies. Compare the plans and read back exact
  tags, owners, nonces, full heads and outcomes with
  `reviewer_cli coord-state gitea "$repo" "$number"` and the raw refs.
  On interruption hold both services stopped. Never blindly repeat or delete tags.
  Finish on an exact landed marker. An unconfirmed migrated send requires stopped
  owner and Gitea admin proof of a serving-process restart after `pubsent` before
  forced void. A missing migrated send tag without a marker remains blocked.
  Resolve every ambiguity, outstanding right, draft and lease before startup.

**Precedent, owner decision 2026-12-20 11:05Z ("Skip export, continue").** Both
0.3.0 dry runs refused with `multiple possibly sent heads without markers` and the
exporter has no per-PR exclusion. The only actionable rows were 10 `ambiguous POST`
quarantines per host on six PRs closed between 09-07 and 10-09. No review by the
same bot existed at 19 of the 20 heads; the twentieth was an orphan PENDING draft
on a merged PR. The serving Gitea process had started after the last such POST.
The apply was skipped, so no migrated rights exist. The decision packet, refusal
outputs and per-head forge evidence are in that window's escrow. Skipping is an
owner exception, not a runbook path: take it only with equivalent evidence and the
owner's word. Standing condition: **if `cchifor/ailab#835` or `cchifor/platform#2099`
is reopened**, reconcile its quarantined heads against the escrowed evidence and
check the first packaged review by hand before any merge.

#### Activate, validate and enable merges

1. For polling, leave the legacy hooks inactive and create no new hooks.
   For webhook intake only, have the org owner activate the two packaged
   hooks and verify their URLs and four events. Keep the merge freeze intact.
   With scheduled convergence suspended, deploy only the owner-approved
   immutable inventory revisions locally. Read `REINSTALL_SHA` from escrow,
   compare it with the change record and set `HOLD_SHA` and `CUT_SHA` to the
   full current PR head SHAs. Independently copy `LEDGER_HOLD_SHA` and
   `LEDGER_CUT_SHA` from the step A ledger entries for the PR heads both bots
   approved. Require an exact match for each head before entering HOLD.
   From the repository root, check that HOLD changes exactly the two files
   listed below, then inspect the full diff.

   ```bash
   set -euo pipefail
   git fetch origin main
   test "$(git rev-parse origin/main)" = "${REINSTALL_SHA:?}"
   test "${HOLD_SHA:?}" = "${LEDGER_HOLD_SHA:?}"
   test "${CUT_SHA:?}" = "${LEDGER_CUT_SHA:?}"
   test "$(git rev-parse "${HOLD_SHA}^1")" = "$REINSTALL_SHA"
   test -z "$(git status --porcelain)"
   hold_paths=$(git diff --name-only "$REINSTALL_SHA" "$HOLD_SHA")
   test "$hold_paths" = "$(printf '%s\n' ansible/group_vars/reviewers.yml scripts/tests/test_reviewbot.py)"
   git diff "$REINSTALL_SHA" "$HOLD_SHA"
   ```

   Require `pr_reviewer_mode: packaged`, `pr_reviewer_reserved_repos: []`,
   `pr_reviewer_legacy_removed: false`, `pr_reviewer_review_approve: false`
   and `pr_reviewer_packaged_intake: poll` for both hosts. Set `CHECKED_IN_MODE`
   in `scripts/tests/test_reviewbot.py` to `"packaged"` in the same inventory
   commit. Leave the legacy chunk list intact. After verifying the diff,
   run `git switch --detach "$HOLD_SHA"`.

   For CUT only after F authorizes the transition, repeat the clean tree and
   unchanged main checks. Recheck the PR heads against the step A ledger
   and verify the full CUT diff changes only the approval switch to true.

   ```bash
   test "${HOLD_SHA:?}" = "${LEDGER_HOLD_SHA:?}"
   test "${CUT_SHA:?}" = "${LEDGER_CUT_SHA:?}"
   test "$(git rev-parse "${CUT_SHA}^1")" = "$HOLD_SHA"
   git diff "$HOLD_SHA" "$CUT_SHA"
   ```

   Run `git switch --detach "$CUT_SHA"`. Abort on any discrepancy. Never repin in place.
   From the reviewed revision in `ansible/` run
   `ansible-playbook reviewers.yml -t reviewbot` without limits or serial batches.
   Require two successful recaps, legacy stopped and disabled, packaged enabled
   and active. In webhook mode also verify signed delivery. HTTP 202 alone
   does not prove admission.
2. On each host check health and authenticated status over loopback. Supply
   the read and admin tokens separately on stdin from the operator's secure
   store, one call at a time, with tracing off. The shell function takes one
   line of bearer input and keeps the header out of curl's arguments.

   ```bash
   set +x
   set -o pipefail
   base=http://127.0.0.1:8478
   reviewer_api() {
     local bearer
     IFS= read -rs bearer || return 1
     printf 'Authorization: Bearer %s\n' "$bearer" |
       curl -q -fsS -H @- -H 'Content-Type: application/json' "$base/api/v1/$1" "${@:2}"
   }
   curl -q -fsS "$base/healthz" | jq -e '.ok'
   reviewer_api status                                   # read
   reviewer_api tools/reviewer_pause -d '{}' | jq -e '.paused == true'   # admin
   reviewer_api status                                   # read, verify paused
   reviewer_api tools/reviewer_resume -d '{}' | jq -e '.paused == false' # admin
   reviewer_api status                                   # read, verify resumed
   ```

   Verify both instance names, kinds, routes, all eleven repos, empty reservations,
   current epoch and policy, recent successful discovery for each repo, healthy
   seats, no fences, held rights or unanswered calls. Verify anonymous status
   and read-token administration are denied. Pause stops new claims and merge
   attempts. Let in-flight calls finish.

   Verify `reviewer-metrics.timer` is active on both hosts. Every 60 seconds
   it fetches `http://127.0.0.1:8478/metrics` without a token and atomically
   replaces `/var/lib/prometheus/node-exporter/reviewer.prom`. Check Prometheus
   for two hosts and eleven repo series per host. Require every
   `reviewer_discovery_last_success_timestamp_seconds` to be positive and
   advancing. Until the first successful listing, discovery age measures process age.

   ```promql
   count by (instance) (reviewer_discovery_age_seconds{job="reviewer-node"})
   min by (instance) (reviewer_discovery_last_success_timestamp_seconds{job="reviewer-node"})
   max by (instance) (reviewer_discovery_age_seconds{job="reviewer-node"})
   time() - reviewer_export_timestamp_seconds{job="reviewer-node"}
   ```

   Confirm the `packaged-reviewer` rules are loaded and quiet.
   `ReviewerDiscoveryStale` watches the oldest listing per host (>600s for
   10m, ten nominal sweeps). `ReviewerExporterStale` watches the last export
   (>300s for 10m, five missed ticks). A failed fetch leaves the previous
   timestamp and `reviewer_up=1` in place. Check both the timer and service
   journals. `ReviewerServiceDown` needs an explicit down signal, such as an
   inactive unit from the optional systemd collector. Missing packaged series
   are silent by design, so verify the counts and freshness before proceeding.
3. Open three controlled fresh PRs labelled `no-automerge`. Use a small ordinary
   PR, a **large PR in an ordinary repository** exercising default multipart
   mode and a **large `cchifor/forge` PR** exercising strict raw-diff mode.
   Require multiple parts on both large PRs. Verify the selected mode and full
   part coverage for each kind in the logs and coordination records. Check
   strict coverage against the raw Forge diff. Require real model work by
   **each kind on every PR**, exactly one submitted final review per kind on
   each head and no merge. Check authenticated markers, full heads and bases.
   Confirm no duplicate calls or posts on subsequent successful sweeps or
   webhook redelivery if enabled. Investigate any extra verdict, wrong mode
   or missing part.
4. **Audit every open PR again before enabling merges.** Re-read both bot histories,
   original and current base, head, complete diff including both rename sides,
   author grants, labels, guarded paths, current clean pair, independent current
   owner consent where required, objections, green CI, mergeability and actual
   server protections. Workbricks needs fresh consent even after a clean main
   merge. Hold unresolved heads with verified `no-automerge`. Include previously
   approved heads that can merge on the very next sweep. Record the expected
   eligible set with the owner. Keep one clean green labelled control held and
   designate one eligible PR for the first merge. Automerge is one global flag and
   both instances sweep every repository, so put `no-automerge` on **every** open
   PR in the eleven repositories except the designated one, drafts and ineligible
   heads included, record each label you add, and verify by a full inventory count
   that exactly one open PR is unlabelled. Ask for an observation window with no new
   PRs, reopens, pushes to open PRs or label changes. **The designated PR must not
   touch any of its branch's `protected_file_patterns`** (read the protection as an
   admin): Gitea answers 405 to every bot merge of such a PR and the engine retries
   it every sweep. On 2026-12-20 the first designation, repository-template#35,
   changed `mise.toml` and was refused; a clean green control was released instead.
   Keep two records: the **blanket window vetoes** you add for this step, and the
   **for-cause holds** (unresolved heads, the labelled control, owner holds).
5. **Only the owner** changes `automerge` to true on coordination main, preserving
   the epoch and all other policy fields. Verify both readers see the new digest.
   Confirm the first merge at the audited full head, the labelled control still
   open after a successful sweep, and no unexpected merge. On any failure restore
   false immediately and follow H. Return to G for the inventory merge,
   tree comparison and unchanged two-host converge before scheduler release.
6. **Only after step 5 has confirmed the first merge and the held control**, and
   the owner has agreed the expected eligible set from step 4, remove the blanket
   window vetoes, and only those: revalidate each head, remove the label, log it,
   and re-read. Every engine-eligible PR becomes mergeable at that moment. Keep the
   for-cause holds. If step 5 fails or rollback starts, leave every veto in place.

#### Protected files and the reviewer policy

Gitea's per-branch `protected_file_patterns` refuse every non-admin merge that
touches a listed file (HTTP 405), and the reviewer policy does not know about them:
the engine counts such a PR as eligible and retries the merge on every sweep
(`merge_holds{reason="merge-blocked"}`). Mirror each repository's patterns into the
policy's `owner_approval_paths_by_repo` so the engine holds it as `owner-approval`
instead. The policy accepts exact file paths and directory prefixes ending in `/`:
write `dir/**` as `dir/` and keep exact names. A pattern with a wildcard inside a
name has no exact equivalent: list the matching files or keep the PR vetoed. Leave
`owner_approvers_by_repo` unset for a repository whose holds only an admin can
merge, so the hold never turns into a 405 loop. The owner merges those PRs by
hand. For `cchifor/repository-template` (main, 2026-12-20):

```json
"cchifor/repository-template": [".gitea/", "scripts/guards/", "scripts/tools/",
  "scripts/deploy/", "scripts/test.sh", ".gitleaks.toml", ".gitleaksignore",
  ".pre-commit-config.yaml", ".gitattributes", "mise.toml"]
```

Read every other repository's protection as an admin and add its entries the
same way. This is a policy write on coordination main: the owner token, a new
canonical digest on both readers, and an unchanged epoch. The mirror is a copy:
before every reviewer window, and after any change to branch protection, read
each protection again and diff its patterns against `owner_approval_paths_by_repo`.
Gitea may match these patterns case-insensitively while the policy matches exact
paths, so list any case variant that exists in the tree, or keep such a PR vetoed.

**A decided change of `policy.json`** goes in as one commit that the operator sends with
`scripts/reviewer-policy-edit.py`. The policy is private, so this repository holds only the change, in the code of that
tool. The present one adds three more paths to the owner's paths of `cchifor/ailab` (`owner_approval_paths_by_repo`):
`.gitea/workflows/s2s-phase4.yaml`, `.gitea/workflows/edge-runtime.yaml` and
`.gitea/workflows/workbricks-c1-provision.yaml`, as the role's `pr_reviewer_owner_approval_paths_by_repo` names them.
They hold three suites that were steps of the owner-only `manifests.yaml` until #3071 (2027-01-01). It starts from the
commit of `chifor/reviewer-coord` `main` that the tool names (`BEFORE_COMMIT`). The one before it, which that commit
holds, added `scripts/relay-operator.py` and `scripts/relay-admin-call.py` to the same list. `epoch` and `v` stay: a
reviewer that sees another epoch stops until it is restarted.

The tool knows two files, the one before and the one after the change, and does nothing while another one is live. It
finds both itself, through git in the forge's pod, so nobody copies the policy or builds a request. It starts a write only
while `main` there is still the commit that the operator read, and the forge refuses the write when `policy.json` has changed
since. A commit of another file in between does not stop it: the new policy is live then, and the tool names that file.
Nobody types a token: `gitea-owner-op.sh` makes one for the one run and deletes it.

1. dsh has no access to the five repositories (ended 2026-12-28: `dsh-collaborator-readout.sql`,
   `dsh-collaborator-remove.ops` and the read-out again, `owner-credentials.md`). The write still proves it first: while
   dsh is a collaborator of one of them, the tool sends no write, ends with `NOT LIVE` and names the repository.
2. Look at it. This sends nothing, and prints every line it would add or remove:

   ```bash
   python3 scripts/reviewer-policy-edit.py write
   ```

   It prints exactly three lines with `+` and none with `-`: `+ owner_approval_paths_by_repo > cchifor/ailab: "…"`,
   one for each path above. If the list has one of them already, or in another spelling (another letter case, a `/` in
   front), the tool refuses and says which, and nothing is sent.
3. The same with `--execute`. It ends with `LIVE`, the digest that both reviewers must report, and the ids of the new
   commit and file. After `NOT LIVE` its last lines say why, and what comes next: no write was sent, the forge refused it, or
   the answer was lost. After `NOT KNOWN` run `reviewer-policy-edit.py verify` first. The same command may always run again:
   it reads first, and never writes twice.
4. As root on **each** reviewer host. Both must print that digest (`reviewer-policy-edit.py verify` shows it again). A
   running reviewer reads the policy again before every step, so nothing is restarted, and `reviewer_fenced` stays 0 on
   both.

   ```bash
   /opt/reviewer/"${SHA:?}"/bin/reviewer policy gitea -c /etc/reviewer/config.toml | jq -cS . | sha256sum
   ```

5. Keep the new file in the escrow, in place of the old copy: on dev-operator, where the operator's owner steps run
   (not the workstation), as `~/escrow/reviewer-policy/policy.json`. This is the `$ESCROW/policy.json` that the reviewer
   window reads ("Window conditions" under "Full reviewer cutover", above). The directory has mode 700 and the file is
   written with umask 077, by the same read-only blob read the tool uses: no token. `BLOB` and `COMMIT` are the new
   file's and the new commit's ids from step 3; `BYTES` and `SUM` are the size and sha256 on the `new:` line of step 2.
   The file holds no credential, but it is private: it stays in that directory.

   ```bash
   # dev-operator, in a login shell (it sets KUBECONFIG). One subshell that stops at the first failure: nothing may
   # follow it on the same line, because after && or || bash no longer stops there.
   (
     set -euo pipefail
     trap 'echo "NOT KEPT: the copy there is unchanged"' ERR
     : "${BLOB:?}" "${COMMIT:?}" "${BYTES:?}" "${SUM:?}"
     umask 077
     mkdir -p ~/escrow/reviewer-policy
     chmod 700 ~/escrow/reviewer-policy
     cd ~/escrow/reviewer-policy
     pod=$(kubectl --context admin@ai -n gitea get pod \
       -l app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea --field-selector=status.phase=Running -o name |
       head -n 1)
     [ -n "$pod" ]
     kubectl --context admin@ai -n gitea exec "${pod#pod/}" -c gitea -- \
       git -C /data/git/gitea-repositories/chifor/reviewer-coord.git cat-file blob "$BLOB" > policy.json.new
     [ "$(wc -c < policy.json.new)" = "$BYTES" ]
     [ "$(sha256sum < policy.json.new | cut -d' ' -f1)" = "$SUM" ]
     mv policy.json.new policy.json
     printf 'blob %s\nreviewer-coord main %s\nbytes %s\nsha256 %s\nkept %s\n' \
       "$BLOB" "$COMMIT" "$BYTES" "$SUM" "$(date -u +%FT%TZ)" > NOTE
     echo KEPT
   )
   ```

   Only a last line `KEPT` means the copy was replaced. A step that fails stops the subshell, with `NOT KEPT` or the
   shell's own error (a variable not set), and nothing is written outside that directory. After a size or sum that
   differs, `policy.json.new` stays beside the old copy: read again. This copy was not kept for the changes before the
   one of 2027-01-01 (the three workflows); it is kept from that change on.

**To stop a run**, press Ctrl-C once. The tool answers at once: with `stopped`, or after `EXECUTE` with `the run is
stopping`. If no answer comes, the signal did not arrive: send it from another window with
`docker kill --signal INT relay-owner-op`, the name the container was started with (`docker run --name relay-owner-op
--stop-timeout 420 ...`). The call that is under way ends first, which can take a minute, then the owner token is deleted,
and the tool says how things stand:

| Last lines | What it means |
| --- | --- |
| `stopped (SIGINT), nothing was sent` | The run had not begun. |
| `NOT LIVE`, `No PUT was sent` | The old file is live. Nothing has changed. |
| `LIVE`, `came too late` | The write had begun, and the new file is live. `undo` takes it back. |
| `NOT LIVE` with a lost answer, or `NOT KNOWN` | Run `reviewer-policy-edit.py verify` in a minute. |
| Exit 5 | The owner token may still exist, and in a container nobody deletes it any more: the script ends together with the tool. Delete it by the name in the output, as `owner-credentials.md` says for exit 5. List the `chifor` tokens again: the name must be gone. Then `verify`. |

- Closing the window or losing the connection may not stop it: a run in a container goes on to its end, and writes.
- Without that `--stop-timeout`, `docker stop` kills after 10 seconds, which can be too early for the token.
- After a hard kill or a crash the token can be left. The operator looks for one of `chifor` whose name begins with
  `owner-op-reviewer-policy-put-`, deletes it as after exit 5, and then runs `verify`.

If a reviewer refuses the new file, it stops all its work. **To undo**, run `reviewer-policy-edit.py undo`, then the same
with `--execute`: it puts back the exact bytes from before, also when other files of that `main` have changed since.
For the next change, a reviewed pull request puts the new start and the new change into the tool.

**The act that completes the list** comes after that change, and **not before the owner's yes**. It was done on 2026-12-28
(`2f2f185d`); a later entry goes in as a decided change, as above. The act is a pull request in `chifor/reviewer-coord` with
two files: `policy.json` with the reviewed list (`pr_reviewer_owner_approval_paths_by_repo`), and the record of the files
below every path that the list begins to protect (`relay-agent-automation.md`, "The owner's act that fills the list").
`scripts/reviewer-list-complete.py` makes both files, opens the pull request, merges exactly the commit that was reviewed,
and can take the act back. Without `--execute` it shows the difference and every call, and sends nothing.

**The tool does not check the owner's yes.** Before every line with `--execute`, the undo included, the operator reads the
owner's approval of this act on the forge and names in the step where it stands. Without it the operator stops. The act can
be taken back: `undo-open` and `undo-merge` put back the exact bytes from before.

1. Take the ids, each with its full 40 characters. `reviewer-policy-edit.py verify` prints the first two. The third is the
   commit on `main` of `cchifor/ailab` with the reviewed list and files.

   ```bash
   IDS="--main ${MAIN:?} --policy ${POLICY:?} --cut ${CUT:?}"
   ```

2. Look at it. Read the owner's approval and name where it stands. Then the same line with `--execute`. The token is the one
   for `relay_agent_final_cut.py compare`; its account reads both repositories. The output names every path that the list
   begins to protect. It ends with `READY` and the commit to review:

   ```bash
   printf '%s\n' "$FORGE_TOKEN" | python3 scripts/reviewer-list-complete.py open $IDS
   ```

3. After the review of that commit, the same way: first without `--execute`, then the owner's approval, then with it. It ends
   with `MERGED`, the ids of the new commit and file, and the digest:

   ```bash
   printf '%s\n' "$FORGE_TOKEN" | python3 scripts/reviewer-list-complete.py merge $IDS --head "${HEAD_COMMIT:?}"
   ```

4. Both reviewers must print that digest (step 4 above). Then `relay_agent_final_cut.py compare` without a manifest.

If step 3 refuses because a file of the record has changed, look at the change. Then take a newer commit as `CUT` and begin
again with step 1. That gives a new branch and a new pull request. The earlier one stays open and is not to be merged.

**To stop a run**, press Ctrl-C once, or send the signal from another window, as above. The call that is under way ends first, then its
owner token is deleted. No further call is sent. The last lines name the branch that is there by then: go on with the same line, or
delete that branch on the forge. Exit 5 means the same as above, for a token whose name begins with `owner-op-reviewer-list-`.

If an answer was lost or a run was cut off, run the same line again: it reads first. **To undo**, set `MAIN` and `POLICY`
anew, to the two ids that the merge printed. It is a second pull request, which puts back the exact bytes from before. Each
line first as it stands, then the owner's approval of the undo, then the same with `--execute`. The first one then ends with
`READY` and the commit for `HEAD_COMMIT`:

```bash
printf '%s\n' "$FORGE_TOKEN" | python3 scripts/reviewer-list-complete.py undo-open --main "${MAIN:?}" --policy "${POLICY:?}"
printf '%s\n' "$FORGE_TOKEN" | python3 scripts/reviewer-list-complete.py undo-merge --main "${MAIN:?}" --policy "${POLICY:?}" --head "${HEAD_COMMIT:?}"
```

#### Optional removal as a separate step after validation

**Leave `pr_reviewer_legacy_removed: false` through activation and validation.**
Removal is never automatic. After the audit, first merge and held control pass,
obtain a separate owner decision. If deferring, leave both legacy units and
timers stopped and disabled, old hooks inactive and escrow intact. Complete the
scheduler checks in G. For later removal suspend convergence again, freeze
changes, recheck validation and confirm the escrow and reinstall revision.

For explicit removal, keep the scheduler suspended. Re-verify both workstation
archives against the change record. In a separate reviewed inventory PR set
`pr_reviewer_legacy_removed: true` for the group and supply both lowercase
64-hex values in **each host's own** `host_vars/reviewer-N.yml`.

- `pr_reviewer_legacy_archive_sha256` is the SHA-256 of that host's checkpointed
  `state.sqlite`, including committed WAL data.
- `pr_reviewer_legacy_manifest_sha256` is the SHA-256 of that host's verified
  `manifest.json`.

Converge both with `ansible-playbook reviewers.yml -t reviewbot`. On the first
pass the role recomputes each manifest on its host. A missing peer, incomplete
deployment, nonempty WAL or journal, or either mismatched digest blocks deletion.
After both hosts pass, the role writes a root-only progress marker on each
before closing the port or deleting files. It removes the verified local
timers and drop-ins and checks that all manifest paths are gone after reload.
It writes the receipt before deleting state, then clears the progress marker.
After both succeed, have the org owner delete the two verified legacy hooks.
Only for webhook intake, confirm the packaged hooks remain active. The role's
hook check is read-only. The removal change must also retire the legacy
`reviewbot_*` alerts and fixtures in `reviewbot-rules.yaml` and its matching test,
preserving VM and log shipping coverage. Until removal the stopped legacy
heartbeat can alert on its old textfile.

Verify no reviewbot unit, timers, drop-ins, 8477 rule or listener, legacy code,
`/etc/reviewbot` credentials or `/var/lib/reviewbot` remain. Keep the root-only
`/var/lib/reviewbot-removed.sha256` receipt binding both digests and the inventory
values for repeat converges. Verify `/var/lib/reviewbot-removing.sha256` is gone.

**Resume an interrupted removal**

1. Keep the freeze and scheduler suspension in effect. Confirm both packaged
   instances are healthy and both legacy services and all legacy timers remain
   stopped and disabled or absent. Keep legacy hooks inactive. Recheck both
   workstation archives with `sha256sum -c SHA256SUMS` in each checkpoint
   directory and compare both hashes to the independent record and inventory.
2. On each host inspect `/var/lib/reviewbot-removing.sha256` (progress) and
   `/var/lib/reviewbot-removed.sha256` (receipt) with `sudo stat` and `sudo cat`
   where present. Each must be a root-owned regular file with mode 0600
   starting with `<database SHA-256>:<manifest SHA-256>`. The receipt ends
   there with no newline. Progress has a second line containing the original
   canonical manifest without a trailing newline. A digest-only progress
   marker cannot authorize a retry. From the same reviewed checkout root,
   set `db_sha` and `manifest_sha` to the verified digests for each target.

   ```bash
   set -euo pipefail
   timers=$(ssh "${target:?}" 'sudo -n bash -s' < ansible/roles/pr_reviewer/files/legacy-timers.sh |
     python3 -c 'import json, shlex, sys
   print(shlex.quote(json.dumps(sys.stdin.read().splitlines())))')
   ssh "$target" "cd / && sudo -n /usr/bin/python3 -I - --timers $timers --check ${db_sha:?} ${manifest_sha:?}" \
     < ansible/roles/pr_reviewer/files/legacy-manifest.py |
     python3 -c 'import json, sys; print(json.load(sys.stdin)["status"])'
   ```

   An untouched host must report `verified`. With progress, require
   `resuming` or `absent`. The helper checks the saved manifest against escrow
   and accepts only deletions. It also checks saved timer names when removal
   has already hidden a timer from systemd. Any new or changed entry
   blocks the retry. A receipt requires `absent`. If `/var/lib/reviewbot` still
   exists, **even with a receipt**, verify
   `sudo sha256sum /var/lib/reviewbot/state.sqlite` against escrow and require
   absent or empty WAL and journal. Missing state requires a matching receipt.
3. If all checks pass, from `ansible/` rerun
   `ansible-playbook reviewers.yml -t reviewbot` on both hosts at the same
   removal revision with unchanged inventory. Require two successful recaps
   and repeat the removal and hook checks above. On any discrepancy, including
   a partial tree without a marker or a missing DB inside a surviving directory,
   hold the freeze and reconcile against escrow with the owner. Never fabricate
   markers or substitute fresh local digests. For rollback use the reinstall
   procedure below.

**Close the separate removal window.** If deferred, use G for handoff.
After removal recheck packaged
reviews, both OpenBao agents, hooks, alerts and reviewer-2's publisher.
Verify a repeat converge and that main matches the validated inventory.
Release the freeze, re-enable `ailab-fleet-converge` with the command above,
confirm Ready and check the next run's revision and recaps.

#### Rollback before removal or reinstall afterwards

Freeze again, keep scheduled convergence suspended, have the owner set
`automerge=false`, disable packaged hooks if used and pause both instances. Drain
calls and inspect actual reviews and merges. If control is lost, stop both
immediately and treat interrupted sends as uncertain.
Run `ansible-playbook -i ../inventory/hosts.yml reviewers.yml -t reviewbot -e pr_reviewer_mode=off` on
the whole fleet and verify both services stopped and disabled everywhere.
Verify the metrics timer, its service and `reviewer.prom` are gone on both hosts.
This emergency stop works even with `pr_reviewer_legacy_removed: true`.
It skips removal and needs no escrow digests. Clear the switch on both
hosts before selecting legacy or staged.
If the role detects both units enabled, stop and disable both manually after
draining, then repeat the play. Preserve tags and journals. Reconcile all changed heads,
rights, pending drafts, possibly sent reviews, merge results and both queues
against authenticated evidence. Legacy cannot see packaged rights. Keep both
stopped until every possible send is accounted for. Escalate any bad merge
to the owner.

**Before removal**, retain the frozen state and both flags. **After removal
or partial removal, rollback requires reinstalling.** Use exactly the recorded
ailab `REINSTALL_SHA` (the last main commit before the cutover inventory PR)
for the role and inventory, plus each host's own checkpointed DB from
workstation escrow. The role at that revision installs the Python files and
renders the unit and config. Preserve the packaged agent and credentials.
Verify the legacy SOPS inputs at that revision are still valid, router grants
work and the owner has restored both active signed 8477 hooks under the freeze.

For each missing DB, use the same workstation `ESCROW`, `host` and `target`
mapping as at archive time. Check both hashes against the independent change
record, recheck the files with `--tar` and inspect a disposable DB restore.
Preserve any surviving state or sidecars separately for reconciliation. Never
overwrite a live or newer DB. With a clean destination and both services off,
restore as the inventory's legacy service user `c4`.

```bash
set -euo pipefail
d=${ESCROW:?}/${host:?}/checkpoint
(cd "$d" && sha256sum -c SHA256SUMS)
ssh "${target:?}" 'sudo -n install -d -o c4 -g c4 -m 0750 /var/lib/reviewbot &&
  cd /var/lib/reviewbot && entries=$(ls -A) && test -z "$entries" &&
  sudo -n install -o c4 -g c4 -m 0600 /dev/stdin state.sqlite' < "$d/state.sqlite"
ssh "$target" 'sudo -n sha256sum /var/lib/reviewbot/state.sqlite'
```

Compare the restored hash with the recorded DB digest. Do not replay the
pre-checkpoint WAL. Review any local drop-ins and timers from `files.tar`
separately. Restore needed overrides from escrow before starting, keeping
timers disabled. The role does not create local overrides.

For both rollback paths, use a clean ailab checkout on the workstation and
the full SHA from the change record. Recreate both flags **before** the role
starts either legacy unit. The pinned inventory restores the Forge reservation
and chunk profiles. Pass actual booleans in extra vars.

```bash
set -euo pipefail
git switch --detach "${REINSTALL_SHA:?}"
test "$(git rev-parse HEAD)" = "$REINSTALL_SHA"
cd ansible
ansible reviewers -b -m file -a 'path=/etc/reviewbot state=directory owner=c4 group=c4 mode=0750'
ansible reviewers -b -m command -a 'touch /etc/reviewbot/inhibit /etc/reviewbot/posting-disabled'
ansible-playbook reviewers.yml -t reviewbot \
  -e '{"pr_reviewer_mode":"legacy","pr_reviewer_legacy_removed":false,"pr_reviewer_automerge":false,"pr_reviewer_max_diff_bytes":400000}'
```

Verify both recaps, legacy code, config, unit, firewall, flags, ownership and
startup recovery. Confirm only legacy is active and inspect both queues.
Prepare the same legacy settings and disabled merges for reviewed main inventory.
Complete step H's per-head veto or owner acceptance and frozen audit first.
Only after reconciliation, restore each host's timer enablement from its
`timers.before` record. Enable only previously enabled units and start only
previously active timers. Check for catch-up runs and verify both states.
Clear only the window's flags together. Verify signed delivery, successful sweeps,
Forge handling and no duplicate reviews before the owner restores legacy merges.
Follow H for the main-to-legacy comparison and scheduler release. Keep any
unmerged cutover inventory out of main.

### Seats: the codex persona holds several subscriptions

> **RETIRED 2026-10-26: both personas review through llm-router only** (§ "Router seats" below).
> The subscription seats are gone from `pr_reviewer_llm_seats` and their users were removed
> (`pr_reviewer_retired_seat_users`), so reviewbot runs no CLI, no sudo and no usage watchdog, and
> reviewbot.service has NoNewPrivileges again. This section is kept as the record of how the seats
> worked and as the rollback procedure (restore the seat list from git, then log each seat in).
> On reviewer-2 one login survives: seat d (`codexrun4`), the LiteLLM `chatgpt/` subscription, now
> owned by the `dsh_codex_publisher` role and renewed by `codex-seat-renew@codexrun4.timer`
> (dsh.md § "Codex subscriptions").

reviewer-2 runs `pr_reviewer_llm_seats` — a list of `{name, sudo_user, home?}`, one ChatGPT
subscription each, one OS user each — plus `pr_reviewer_llm_seats_staged`, the same shape for a
seat that is provisioned but not yet served. Live since 2026-09-16 (a, b, c) and 2026-09-19 (d,
staged in the morning, logged in and activated the same day); emails from
`reviewbot_llm_seat_info` on 2026-09-19:

| seat | user | account | email | feeds |
|---|---|---|---|---|
| `a` | `codexrun` | `cfdea639…` (shared with the AgentForge dev agents) | `chifor@gmail.com` | reviews only |
| `b` | `codexrun2` | `9c8a8cfb…` | `realjaysage@gmail.com` | reviews + dsh's native `openai-codex` provider (`af/dsh/credentials`, `docs/runbooks/dsh.md` § Codex subscriptions) |
| `c` | `codexrun3` | `11c52fea…` | `constantin.chifor@strive.us` | reviews only |
| `d` | `codexrun4` | `841dae14…` | `realjaynesage@gmail.com` | reviews + LiteLLM's `chatgpt/` route (`af/litellm/chatgpt`, ADR 0026); logged in 2026-09-19, active since PR 3 the same day |

**One user per seat is not tidiness.** `_run_llm` binds the isolated 0700 tmpdir, the answer
read-back, the credential scan and the cleanup to a single sudo user for a whole invocation, so a
shared home would put every credential within reach of one prompt-injected diff.

**Selection is STICKY**: seat `a` carries everything until it refuses, then `b`, and it stays on
`b` — it does not drift back when `a`'s park lapses. Round-robin would drive both accounts to
their walls simultaneously and turn two staggered recoveries into one synchronised outage.

`pr_reviewer_llm_seats: []` (reviewer-1, and any host that has not been migrated) is not a
special case: reviewbot synthesises one seat named `default` from `pr_reviewer_llm_sudo_user` and
runs the identical code path.

**Adding a seat. THE ORDER IS THE PROCEDURE** — get it wrong and reviewbot runs with a seat that
has no credential, which fails as an ORDINARY error rather than a `RateLimited`, so it never parks
and burns the PR's attempts toward quarantine. Since 2026-09-19 the order is expressed in
configuration rather than in the operator's memory: `pr_reviewer_llm_seats_staged` (ADR 0026)
provisions a seat exactly like a served one — user, `0700 ~/.codex`, model pin, sudoers — but does
NOT render it into reviewbot's `config.json`, so reviewbot never learns of it until it is moved.
`pr_reviewer_seats_effective` (the list the provisioning tasks iterate) is the active list plus the
staged ones. The `seats` tag provisions WITHOUT touching reviewbot.py or restarting the service
(none of those tasks notify the restart handler).

1. **Stage it in `ansible/host_vars/reviewer-2.yml`**: add `{name, sudo_user, home?}` to
   `pr_reviewer_llm_seats_staged`. If the seat feeds a consumer, add its projection to
   `dsh_codex_publisher.projections` with `optional: true` (`docs/runbooks/dsh.md` § Codex
   subscriptions).
2. **Provision the user only** — no config change, no restart, so the not-yet-credentialled seat is
   never live:
   ```
   ansible-playbook reviewers.yml -l reviewer-2 -t seats          # add ,dsh-codex if a projection was added
   ```
   This creates the user, its `0700 ~/.codex`, the model pin, and rewrites
   `/etc/sudoers.d/reviewbot-llm` with every seat user (active and staged) in one validated file.
3. **Log in DIRECTLY as the seat user** — no scratch HOME, no copy, nothing to delete:
   ```
   ssh c4@192.168.3.25
   sudo -n -u codexrunN HOME=/home/codexrunN setsid nohup /usr/bin/codex login --device-auth \
       > /tmp/seat-N-login.log 2>&1 < /dev/null &
   sleep 10 && cat /tmp/seat-N-login.log    # prints the URL and a one-time code, then polls
   tail -f /tmp/seat-N-login.log            # WAIT for the CLI to report success before anything else
   ```
   `--device-auth` is the headless flow and is **absent from `codex login --help`** at 0.153.4 —
   the CLI only names it after a browser login fails. Authenticate against the NEW licence.
4. **Verify the credential as the seat**, reading JSON only:
   ```
   sudo -n -u codexrunN HOME=/home/codexrunN /usr/local/lib/reviewbot/codex-usage.py
   ```
   It exits 0 either way; `"ok": true` and the expected `"email"` are the check. A projection with
   `optional: true` publishes on the publisher's next minute from here.
5. **Activate**: move the entry from `pr_reviewer_llm_seats_staged` to `pr_reviewer_llm_seats`
   (and drop `optional` from its projection), then `-t reviewbot` (`-t reviewbot,dsh-codex` with a
   projection) or a full converge re-renders the config and restarts the service. Confirm with
   `journalctl -u reviewbot | grep "^.*seats:"` and the textfile's `reviewbot_llm_seats_total` /
   `_distinct` / `_available`.

**Why the login is direct and there is no copy step (changed 2026-09-19).** OpenAI refresh tokens
are single-use, so two copies of one family revoke each other on first refresh — that is the
2026-09-10 outage, which took BOTH personas down and did not surface until the access token
expired days later. The earlier procedure logged in under a scratch HOME and `install`ed the
`auth.json` into the seat, one forgotten `rm -rf` away from that outage; logging in as the seat
user means the family has exactly one home from its first second.

**Never add a seat whose account already appears.** `resolve_seats()` reads `tokens.account_id`
from each seat at startup and COLLAPSES duplicates, because rotating inside one account is the
doomed-retry loop the park exists to prevent — it cost 463 refused calls over four days in
September. A collapse is not silent: `reviewbot_llm_seats_distinct` drops below
`reviewbot_llm_seats_total` and **ReviewbotSeatsDegraded** fires. A seat that cannot be `sudo`'d
to is dropped the same way; if NO seat passes its probe, all of them are parked rather than one
being handed work it cannot do.

> **All four licences exist and are served (2026-09-19).** `reviewbot_llm_seat_info` reported
> three distinct codex accounts on reviewer-2 that morning — `chifor@gmail.com` (a),
> `realjaysage@gmail.com` (b), `constantin.chifor@strive.us` (c) — and the same day seat b read
> 100 % of its weekly window (`reviewbot_llm_usage_percent{persona="codex",seat="b"}`), which is
> what dsh's Astra route was living on. Seat d (`codexrun4`, `realjaynesage@gmail.com`, account
> `841dae14…`, plan `prolite`) went through the staged procedure above in one day: staged, logged
> in directly as its user (the ceremony in `docs/runbooks/dsh.md` § Codex subscriptions — the
> publisher's first projection landed and LiteLLM served the route), then moved into
> `pr_reviewer_llm_seats` (sticky order a→b→c→d) with its projection required. The check is
> `reviewbot_llm_seats_distinct{persona="codex"} == 4`. This note replaced a 2026-09-16 one that
> said only two of three licences existed.

**Usage watchdog for codex** (2026-09-19, `pr_reviewer_usage_poll_s: 3600` on reviewer-2). The
same hourly poll as on reviewer-1, with `codex-usage.py` as the probe: run AS each seat, it asks
the CLI's own app server — `codex app-server`, JSON-RPC over stdio, `initialize` →
`account/rateLimits/read` — for the account's windows; no model call, no quota, and the app
server refreshes the ChatGPT token itself, so the claude keepalive has nothing to do here (a
`chatgpt` credential never triggers it). The backend URL behind it answers a script with a 403
challenge page; the CLI is the only door. A window shorter than a day is `session`, the 10080
minute one is `weekly_all`, so the same parks apply: a spent weekly window parks the seat until
the API's own reset. Identity (email, plan, account id) is read from the seat's access-token JWT
claims in `~/.codex/auth.json` — never verified, never printed. Same metrics and panels as the
claude persona under `persona="codex"`; `ReviewbotUsageProbeFailing` fires after 3 h of failed
probes, and the manual check is `sudo -n -u <seat user> HOME=/home/<seat user>
/usr/local/lib/reviewbot/codex-usage.py`. Re-login a seat with `codex login` as its user.

### Seats on reviewer-1: the claude persona holds three subscriptions

> **RETIRED 2026-10-26: both personas review through llm-router only** (§ "Router seats" below).
> The subscription seats are gone from `pr_reviewer_llm_seats` and their users were removed
> (`pr_reviewer_retired_seat_users`), so reviewbot runs no CLI, no sudo and no usage watchdog, and
> reviewbot.service has NoNewPrivileges again. This section is kept as the record of how the seats
> worked and as the rollback procedure (restore the seat list from git, then log each seat in).
> All three logins had been logged out by the CLI (tokens blanked) since 2026-10-04/16.

Since 2026-09-18 (`plans/2026-09-18-claude-seat-rotation-plan.md`, ADR 0025) reviewer-1 runs the
same `pr_reviewer_llm_seats` rotation as reviewer-2 — sticky selection, lossless park, duplicate
collapse — after its single account spent a whole weekly window and the persona idled for 21 h
with 9 jobs queued and 7 PRs merge-blocked on reviewer-2.

| seat | user | account (`account.uuid` from the probe; browser login since 2026-09-18) |
|---|---|---|
| `a` | `clauderun` | `16976f97…` — the account behind the brokers' `claude-max-1` token |
| `b` | `clauderun2` | `fe33cddd…` — behind `claude-max-2`; also dev-worker-1's interactive login |
| `c` | `clauderun3` | `0ce2e93c…` — also dev-worker-4's interactive login; the seat that carried the persona out of the 2026-09-18 outage |

Three things differ from the codex seats:

1. **Each seat is a browser login in its own HOME** (`/home/<user>/.claude/.credentials.json`),
   made once *as that user*. One login per seat means one refresh-token family per seat, so
   nothing can invalidate anything else — the hazard that makes codex seeding a ceremony is a
   hazard of *copies*, and there are none. **Not the OpenBao setup-tokens** the agentforge
   brokers use: those authenticate for inference but carry only `user:inference`, and
   `/api/oauth/usage` and `/profile` answer `403 oauth_scope_insufficient` — measured on all
   three on 2026-09-18, the day the seats went live on them and were moved off them the same
   afternoon. A seat can still run on a token file (`~/.claude/oauth-token`, which the wrapper
   prefers when present); such a seat is blind to usage and unknown to the identity collapse.

   **Logging a seat in** — the CLI prompts for a pasted code on stdin, so the flow runs detached
   with its stdin held open on a fifo (`/home/c4/seat-login.sh`, kept on the host):
   ```
   ssh c4@192.168.3.24 '/home/c4/seat-login.sh start clauderun2'      # prints the URL to open
   # sign in as THE SEAT'S ACCOUNT in a private window (a warm browser session reuses the
   # wrong account silently - it did, on the first attempt), then:
   ssh c4@192.168.3.24 '/home/c4/seat-login.sh code clauderun2 <pasted code>'
   ssh c4@192.168.3.24 'sudo -n rm -f /home/clauderun2/.claude/oauth-token'     # BEFORE the check
   ssh c4@192.168.3.24 'sudo -n -u clauderun2 HOME=/home/clauderun2 /usr/local/lib/reviewbot/claude-usage.py'
   ```
   The last line is the check that matters: `"ok": true` with the expected `email`. The
   token file is removed first because both the wrapper and the probe PREFER it when present —
   a leftover setup-token keeps answering 403 and the check would be testing the wrong
   credential.
2. **The entry point is `/usr/local/lib/reviewbot/claude-seat.sh`**, not the CLI: with a token
   file it exports it into `CLAUDE_CODE_OAUTH_TOKEN` (sudo resets the environment and shows argv
   to every process, so the HOME is the only place a token may come from); without one it
   simply execs `/usr/bin/claude`, which uses the seat's login.
3. **Identity comes from the API, not a file.** `resolve_seats()` runs
   `/usr/local/lib/reviewbot/claude-usage.py` as each seat (`GET /api/oauth/profile` and
   `/usage` — the calls behind the CLI's `/usage`; they consume no quota) and collapses seats
   that share an `account.uuid`. The same command is the operator's probe (above): it prints the
   account's email and every usage window with its percent and reset time.

**Adding or replacing a seat — the same order as codex, for the same reason** (a seat with no
credential fails as an ordinary error, never parks, and burns the PR's attempts):
edit `host_vars/reviewer-1.yml` → `ansible-playbook reviewers.yml -l reviewer-1 -t seats`
(user, 0700 `~/.claude`, sudoers, the two helpers — NO restart) → log the seat in as above →
`-t reviewbot` (or the converge) to restart → `journalctl -u reviewbot | grep "seats:"` shows
`['a', 'b', 'c']` and the textfile's `reviewbot_llm_seats_distinct{persona="claude"}` reads 3.

**The ladder and the watchdog** (`pr_reviewer_llm_models: [fable, opus, sonnet]`,
`pr_reviewer_usage_poll_s: 3600`). Selection is tier-major, then the sticky seat, then seat
order: any seat that can serve `fable` beats the current seat on `opus`. A refusal moves the
persona DOWN or ACROSS — a model-scoped one (`/usage-credits … switch models`, or a model the
CLI cannot serve) parks that `(seat, model)` pair and the same tier is tried on the next seat;
an account-scoped one (`weekly limit`, `session limit`) parks the whole seat; a tier is left only
when every seat is parked for it, and the descent stays on the sticky seat. The hourly
watchdog moves the persona UP before a park lapses: it runs the probe as every seat, parks and
unparks seats and tiers from the API's own `percent`/`resets_at` (a window at 100 % parks until
its reset, below 100 % clears the park whatever text-derived guess set it), then climbs to the
best tier that is free anywhere. It never moves within a tier. A park that lapses on its own
(or a transient non-limit failure, which parks nothing) lets the next review try the higher
tier again by itself — a refused call costs nothing. Parks stay clamped to 6 h and the next
poll re-extends them, so a dead poller cannot leave a week-long park behind. Read it on the AI
Lab Fleet dashboard: *Active Claude Account* (email), *Active Claude Model*, *Usage Probe*,
*Claude Seats — usage per account and window* (one row per account, with *Login valid until*),
*Parked per Seat — account and per tier*; in the journal: `grep -E "usage|climbing|limited"`.

**The credential keepalive** (`pr_reviewer_usage_keepalive: true`, part of the poll). A browser
login's access token lives ~7–8 h and ONLY the CLI renews it, when it runs as that seat. The
2026-09-18 assumption that "a refused call keeps a parked seat's credential fresh" was wrong for
a seat that is never chosen: selection is sticky, so seats a and b — parked on their weekly
walls while c served — were never run, their tokens expired (18:30Z, 18:48Z) and their probes
answered `profile: HTTP 401; usage: HTTP 401` from 19:10Z on, with nothing to renew them.
`claude auth status` does not refresh. What does: any non-interactive CLI call — the CLI renews
the token BEFORE its API request and persists it even when that request is then refused. So
when the probe reports an expired login, the poll runs `claude-seat.sh -p ok --model haiku
--max-turns 1 --output-format json` as that seat (stdin closed, output discarded, 60 s
timeout), then probes again; measured on seat a: 2 s, refused with 429 at zero cost, token
renewed. Never for a setup-token (no expiry, no refresh); only after the probe actually failed
(a 401, not the clock alone); never while a review's CLI is running as that seat — both paths
hold a per-seat lock (`SEAT_LOCKS`), so a review that rotates onto a seat mid-keepalive waits
for it (≤ 60 s) instead of racing it on the credential file; once per poll. Journal:
`grep keepalive`; metrics: `reviewbot_llm_seat_credential_expires_at_seconds`,
`reviewbot_llm_seat_keepalives_total`, `reviewbot_llm_seat_keepalive_failures_total`.
`ReviewbotUsageProbeFailing` (3 h) therefore now means a login the keepalive could NOT renew —
revoked, or a CLI that changed its non-interactive behaviour — and the answer is a re-login.
Manual equivalent: `sudo -n -u <seat user> env HOME=/home/<seat user> claude -p ok --model
haiku --max-turns 1 --output-format json`.
If `ReviewbotUsageProbeFailing` fires, the seat's login is what needs attention (401 = expired
or revoked, 403 = a token file without `user:profile`) — re-login as above.

**A seat whose login is dead parks itself** (since 2026-10-01). The CLI's `Not logged in ·
Please run /login` is account-scoped: the seat parks for 6 h (`seat '<x>' login unusable (...);
parked 6h` in the journal) and the same review moves on to the next seat — it used to walk the
model ladder on the dead seat and charge the PR, which quarantined platform#1842 and ailab#1005
while two healthy seats sat idle. The hourly probe does the same for a seat with no credential
file or a 401 its keepalive could not cure, and clears the park the first time the seat answers,
so a re-login (above) is picked up within the hour without a restart. A 403 never parks: that is
a token-file seat, which serves. `ReviewbotUsageProbeFailing` still fires for the dead seat, and
it is now a capacity warning rather than an outage — but the re-login is still yours to do.

`~/.claude/projects` under each seat grows by one directory per review — the CLI keys them by
working directory and reviewbot hands it a fresh tmpdir every run; c4's held 1 926 on
2026-09-18. Pre-existing behaviour, now per seat; harmless until the disk says otherwise.

### Router seats: reviews through the LLM router (API key, not a subscription login)

Since 2026-10-07 a seat may be an **API key on the estate's LLM router** (router.chifor.me,
cchifor/llm-router) instead of a CLI login: an entry in `pr_reviewer_llm_seats` carrying
`router_url` (reviewbot.py § router seats). The review is one streamed
`POST /v1/chat/completions` with the same tool-less prompt; the key sits in
`/etc/reviewbot/router-key` (0600, c4), installed from `reviewbot_<persona>_router_key` in
`ansible/secrets/reviewbot.sops.yaml` and read per call (a rotated key needs no restart).

| persona | seat | key | route | state |
|---|---|---|---|---|
| codex (reviewer-2) | `r` | packaged `key_aaf98a32f70f`, legacy `key_4fdbe2b833fe` | `X-Router-Route: reviewer-codex` since 2026-12-25, a router pointer (to `pool-codex-api`, the OpenAI API pool, since 2026-12-24) with `gpt-6.3-astra` then `gpt-6-luna` in `model` | Only seat since 2026-10-26. To change the pool, see [moving a reviewer between pools](llm-router.md#moving-a-reviewer-between-pools-2026-12-25). |
| claude (reviewer-1) | `r` | packaged `key_c19cc30b15eb`, legacy `key_f856495c9b0c` (expires 2027-01-05) | `X-Router-Route: reviewer-claude` since 2026-12-25 (seat `route`), a router pointer to the smart pool `pool-claude`; the tier's model in `model` (seat `models`): `fable`, then `opus`; never `sonnet` | **serving** since 2026-10-26 (`claude-reviewer` 2026-10-13..26); the ONLY seat since 2026-10-26 |

**Router only since 2026-10-26 (owner request).** Each persona has seat `r` and nothing else, so a
router outage pauses reviews - losslessly: the queue is kept and `ReviewbotStalled` fires after
1 h - and, since merges need both personas, merges with them. Neither host falls back to a local CLI.
The router balances the accounts for both personas. `pool-codex` uses three subscription accounts
(`codex`, `codex-2`, `codex-3`). **Renew the keys before they expire** (`key_f856495c9b0c`
2027-01-05): a 401 parks seat `r` for 6 h and the persona stops.

Reviewer-2's ladder is `[astra, luna]`. Its primary and fallback pins use the same tier names,
so `reviewbot_llm_primary_model_info` reports `astra`. The router journal shows which concrete
model served the review. The Codex profile in `group_vars/reviewers.yml` must match reviewer-2
including the ladder, pins and medium effort. Follow the [Forge policy change checks](bounded-pr-reviews.md#changing-a-model-profile)
before deploying profile changes to both hosts.

How it behaves - the existing park machinery, unchanged:

- **Preferred, never sticky.** Within a tier a router seat is always tried first; a subscription
  seat that served while the router was parked hands back as soon as the park lapses.
- **401** (key wrong/expired/revoked) or an unreadable key file: the seat parks 6 h as a dead
  login (`seat 'r' login unusable (...)` in the journal). Re-mint the key (below).
- **403 `ROUTE_NOT_ALLOWED` / 404 `MODEL_NOT_FOUND`**: that (seat, tier) pair parks 6 h; nothing
  else does. A 403 without the router's code (Cloudflare's 1010 page) is an ordinary failure.
- **429** with reason `busy` gets retries in place first (Retry-After, at most 6 × 30 s).
  Any 429 still standing after that (a non-busy one, or a busy one that outlasted its retries)
  parks the requested tier until Retry-After (default 15 min). A provider-wide overload without a
  429 (`UpstreamBusy`) is different: no park, no descent, the job is deferred. Tier-level
  parking applies only to seats with a `route` or a `models` map of distinct models
  (`router_tiers_distinct`); any other router seat parks whole. With time left, the same review can try Luna after Astra or Opus after Fable.
  If both tiers are parked, the job waits. The primary is preferred again as soon as its park expires.
- **5xx / 504 / a stream error chunk / a truncated answer**: an ordinary failure, no park.
- **Output cap (`max_tokens`; reviewer-1 seat `r`: `{ fable: 40000 }` since 2026-10-27).** Sent with every review
  of the tiers it names (a plain int caps every tier). A review that reaches it ends with `finish_reason=length`,
  i.e. a truncated answer: an ordinary failure, and the next tier (opus) is asked, uncapped. Why fable at 40000:
  about twice the longest fable review on record (max 20829 output tokens, 151 reviews 10-22..27), while the
  fable runaways on workbricks docs PRs streamed ~530 s into Claude Code's 64000 default and failed as
  `SEAT_PROTOCOL_ERROR: SDK transport exceeded one model turn`. Opus stays uncapped: its longest review on record
  (36312) is too close to 40000. A cap reviewbot cannot send (not a positive int, or a tier name that is not on
  the ladder) is logged at startup, with what is still sent: `seat 'r': max_tokens for ['opus'] is not a positive
  int - still capped: ['fable']`, or `... - no output cap is sent` when nothing is.
  The router honours it only after llm-router #125 is released **and** the Claude accounts allow output caps
  (`capabilities.maxOutputTokens: true`). Until then it drops the cap and lists it in `x-router-ignored-params`,
  so the setting is harmless before that.
- The router console shows usage per key. The reviewbot usage poller is off on both hosts.
  The separate `dsh_codex_publisher` role handles the LiteLLM login on reviewer-2.

**Minting / rotating a key** - never print it; the router's helper writes it to a 0600 file:

```bash
# on the reviewer, as c4 (the router skill: https://router.chifor.me/agent/skill.md)
curl -fsS https://router.chifor.me/agent/access.py -o /tmp/router-access.py
python3 /tmp/router-access.py --url https://router.chifor.me --name "reviewer-<persona> ..."   --purpose "Automated PR code review ..." --key-file ~/.config/llm-router/key
# -> prints a user code; the router admin approves it (console: Settings, API keys) and picks routes
```

Then escrow it into `reviewbot.sops.yaml` as `reviewbot_<persona>_router_key` - decrypt, add the
leaf, re-encrypt with `sops -e --filename-override ansible/secrets/reviewbot.sops.yaml` and
assert every top-level leaf is `ENC[` (a plain `sops set` writes PLAINTEXT for a key the file's
stored `encrypted_regex` predates) - deploy `reviewers.yml -t reviewbot`, delete the
`~/.config/llm-router/key` copy, and have the admin revoke the old key.

**How the claude persona was turned over** (2026-10-07, after the router gained Claude accounts;
before that its `claude` model answered 429 "No eligible account"): the seat at the top of
`host_vars/reviewer-1.yml` is `{ name: r, sudo_user: "", router_url: "https://router.chifor.me",
key_file: "{{ pr_reviewer_router_key_file }}" }`. It has no `models` map, so every ladder tier
(`fable`, `opus`, `sonnet`) is requested under its own name, which the router serves as a Claude
model. Each tier was probed with a real review first (a 429 there means the router has no eligible
Claude account). Re-probe after any router change. Never point the claude persona at a Codex route:
merges need BOTH personas clean, and two GPT reviews are not two independent reviews.

**Since 2026-10-26** the seat carries `route: pool-claude` and `models: { fable: fable, opus: opus }`,
and the ladder is `[fable, opus]` (owner: reviews on Fable or Opus only, never `sonnet` or lower).
- **The request.** `model` is the tier's model and `X-Router-Route: pool-claude` names the pool: the
  router's model mode, in which the pool's `*` targets serve the model a request names and the smart
  pool picks the account with the most headroom. The response header `x-router-route` says
  `pool-claude`; the journal (`GET /admin/v1/trajectories?principal=key:key_f856495c9b0c`) has the
  account and the model.
- **A non-busy 429 parks the tier, not the seat** (`router_tiers_distinct`, opt-in: only a seat with
  `route` or a `models` map whose tiers differ): no pool account can
  serve `fable` right now, so `(r, fable)` parks until `Retry-After` and the same review asks `opus`.
  If both tiers on `r` are parked, the job waits in the queue. `active_choice` prefers `fable`
  again as soon as its park lapses.
- **Why the change.** The 2026-10-13 route below died silently: once `pool-claude`'s targets became
  `*` (between config revisions 1765 and 1778), a request that names a route carries no model for a
  `*` target (`model_unspecified`). claude-5 reached its weekly wall at 2026-10-26 04:56Z and every
  review was refused in 3 ms with attempts 0 (`429 CAPACITY_UNAVAILABLE: No eligible account`).
- **Probe after any router change**, from reviewer-1 with the seat's key (never printed):
  `curl -s -A reviewbot/1 https://router.chifor.me/v1/chat/completions -H "Authorization: Bearer
  $(cat /etc/reviewbot/router-key)" -H "X-Router-Route: pool-claude" -H "Content-Type:
  application/json" -d '{"model":"fable","messages":[{"role":"user","content":"Reply OK."}]}'`,
  then the same with `opus`.
- **Rollback:** there is no route rollback any more - `claude-reviewer` was retired on 2026-10-26 (router config
  revision 1780; llm-router.md § "Reviewer routes"). To use a different model, change the seat's `models`; to
  restore the old route first re-add its policy (llm-router.md § "Reviewer routes", "To restore it": merge
  it into the current config, full PUT with the current revision, and WITHOUT its dead `pool-claude` fallback -
  see the warning there), then set `model: claude-reviewer` instead of
  `route` + `models`, and deploy
  (`reviewers.yml -l reviewer-1,reviewer-2 -t reviewbot` - both hosts, since the forge chunk lane
  hashes reviewbot.py into its shared policy).

**2026-10-13 to 2026-10-26** the seat carried `model: claude-reviewer`, so every tier asked for that
route (Claude accounts only: claude-5 on `opus`, then `pool-claude`). The owner ruled then that this
persona need not run on `fable`.

What one route for every tier meant (still true of any seat with a single `model`):
- **A router 429** parks seat `r` at account scope, so for every tier at once. The review moves to
  seats a-c; it never walks three identical router tiers.
- **Which 429s park.** reviewbot reads the router's `error.reason`, not only the status
  (`_router_refusal`):
  - **`reason: "busy"`** (`CAPACITY_UNAVAILABLE`: every target of the route is in use) is waited out
    in place, without a park.
  - **Any other 429** parks seat `r` until the `Retry-After` it sends, else for 15 min.
  - **`CLAUDE_BUSY`** carries no `reason`, so it parks. The router raises it when the pod's two Claude
    runs (`MAX_RUNNING`) stayed taken for 60 s, and marks it retryable with `Retry-After: 5`.
  - **Inside the router** it is a failed attempt: `claude-reviewer` moves on to its next attempt (3 in
    all, claude-5 and then `pool-claude`). So reviewbot sees it only when all three attempts each waited
    up to 60 s for a pod run slot, which takes about 3 minutes of a full pod.
  - **The cost** is then a 5 s park of seat `r`. That review runs on seats a-c, and the next one is back
    on the router (preferred, never sticky).
- **A failure that is not a limit** (5xx, a stream error, an empty answer) descends the ladder on the
  SAME seat (`ModelError`). On `r` that re-sends the same route, at most twice, while the attempt
  budget allows (`llm_fallback_min_s`). That amounts to a bounded retry of a route that already fails
  over internally.
- **Seat `r` serves whatever tier the ladder is on,** so it stays preferred even after the ladder has
  descended on seats a-c.
- **Labels name the tier, not the served model.** The tier appears in reviewbot's metrics and logs
  (`reviewbot_llm_active_model_info`, `seat 'r' … on 'fable'`); the posted review's marker carries only
  persona, head and verdict.
  - The model that ran is in the router's journal: `GET /admin/v1/trajectories?route=claude-reviewer`
    gives `accountId`, and `attempt.started` gives the model.
  - The response header `x-router-route` says `claude-reviewer` (claude-5) or `pool-claude`
    (fallback).

**Changing a reviewer's pool.** Since 2026-12-25 each seat names a logical route (`reviewer-claude`,
`reviewer-codex`), a router pointer. Moving a persona to another pool is one repoint on the router, with no
change on the reviewer host and no restart: follow
[moving a reviewer between pools](llm-router.md#moving-a-reviewer-between-pools-2026-12-25).

**Changing the seat's `route` itself** (rare: a rename, or a rollback to a pool name). Grant the new route
on the persona's keys first and keep the old one: a route a key does not list is 403 `ROUTE_NOT_ALLOWED`,
which parks both tiers for 6 h. Then converge both hosts by the packaged upgrade procedure (pause and
drain), verify one served review, and only then drop the old route from the keys.

### When a persona is parked on a subscription rate limit

**Do nothing. It self-heals, and the two obvious interventions both make it worse.** This is the
one failure mode here that is not a fault: the account's quota is spent, reviewbot has noticed, and
it is waiting with the queue intact.

What it looks like:

```
subscription rate-limited; parking the worker for 900s (queue left intact)
job 1526 cchifor/ailab#737 deferred: subscription rate-limited, waiting until ~15m
  (no attempt consumed) [upstream: ...]
```

* **ReviewbotAllSeatsExhausted** is the outage: no seat left to run on. **ReviewbotSeatExhausted**
  is one seat spent while others still serve — capacity, not an outage, and it arrives first.
  `ReviewbotRateLimited` remains the backstop; its counter still means "a job no seat could
  serve", because a refusal run_llm routes around never reaches the worker. Expect
  `ReviewbotQueueBacklog` and `ReviewbotStalled` alongside it; those detect the stall, this one
  attributes it.
* `reviewbot_rate_limited_seconds_remaining` counts down 900 → 0 per cycle. It is a **sawtooth**,
  briefly 0 between parks, so do not read a single 0 as recovery — `reviewbot_llm_rate_limited_total`
  is the honest signal.
* `waiting until ~15m` is `DEFAULT_PARK_S`, **not** a parsed reset: it means upstream named no
  reset we could read, so we re-probe every 15 minutes. `waiting until HH:MM UTC` means we did
  parse one. The `[upstream: ...]` tail is the CLI's own refusal — that is the text that tells you
  whether this is a blip or a spent weekly window.

Why not to intervene:

* **Do NOT `--requeue`.** Nothing is quarantined: the park charges no attempt precisely so a
  rate-limit window cannot exhaust a PR's retry budget. Requeue is a no-op at best.
* **Do NOT restart the service to "clear" it.** The seat park table is in memory, so a
  restart does drop the park — and the worker then walks straight back into the same wall, one
  refused call later — once per SPENT SEAT, since a restart forgets every seat's deadline and
  re-probes them in order. (This is how reviewer-1 came back 4h35m early on 2026-09-13: a service
  restart at 06:38:27 UTC dropped the park, rather than the park lapsing at 11:13. It was NOT the
  daily converge — that runs 03:35 UTC and, per the box above, has never run `reviewers.yml` at
  all; on the evidence it was a hand-run of the playbook. Whoever restarts it gets this for free,
  which is fine when the window has reopened and pointless when it has not.)

Measured behaviour, so you know what normal looks like: the 2026-09-15 codex episode ran
**46 parks over 11h36m**, held 7 PRs, consumed zero attempts, quarantined nothing, and on recovery
drained the whole queue in **~60 seconds**, auto-merging 4 PRs.

The September incident involved a single CLI account (ADR 0024). For recurring limits today,
check the router journal for the affected tier and available pool accounts. The Codex reviewer
can continue on Luna while Astra is parked. If the pool has no capacity for either model,
the queue waits for a tier to reopen.

While a persona is parked, **automerge stops estate-wide** — merging needs every persona in
`merge_personas` clean at the current head, so the healthy reviewer logs `codex=no review` holds
(313 of them during that episode) and `reviewbot_merge_blocked_seconds` climbs. Merging past the
gate by hand is the intended escape hatch; it is silent by design.

### When a review never lands (deadlines, quarantine, requeue)

A persona that produces no verdict blocks the automerge lane: merging requires EVERY configured
persona clean at the current head. The 2026-09-04 incident was exactly this — platform#1067 was
attempted 9 times across 3 heads over 71 minutes and never reviewed, and the operator merged by
hand. Order of diagnosis:

1. **Grafana first, SSH second.** The "PR Reviewers" row on the AI Lab Fleet dashboard has a
   *Reviewer Errors* panel reading both hosts' journals out of Loki (roles/journal_ship ->
   infrastructure/loki-push-gateway, `docs/runbooks/log-store.md`), and a *Reviewer Activity* panel with every posted review and merge.
   In Explore, for the packaged reviewer:
   `{job="host-journal", unit="reviewer.service"} |~ "(?i)(review[.]failed|error|warning)"`, and add
   `|= "1074"` to follow one PR (`unit="reviewbot.service"` for the legacy service's history).
   Only if that is empty is `sudo journalctl -u reviewer -n 50` on the VM worth the trip
   (`-u reviewbot` reads only the stopped legacy service's history). A deadline miss counts as
   `reviewer_reviews_total{result="timeout"}` (the *Review Failures* tile) and means the review
   needs more budget than `llm_timeout_s` (`pr_reviewer_llm_timeout_s`) allows.
   - **Is the host running main?** A `codec can't decode`, or the same failure on every
     attempt, usually means the VM is behind: compare the md5 above and converge before
     debugging any further.
2. `curl -s localhost:9100/metrics | grep reviewer_` — `reviewer_running_job_age_seconds` is the
   current run's age; the packaged reviewer exports no per-run duration, so read finished runs
   from the journal. The `reviewbot_llm_seconds_max` / `reviewbot_llm_output_tokens_max` figures
   on the node are the legacy service's, frozen since the 2026-12-20 cutover. Run length
   tracks REASONING, not diff size: a 2 KB diff has timed out and a 342 KB one has passed.
3. If the deadline is genuinely too tight, raise `pr_reviewer_llm_timeout_s` in the pr_reviewer
   **role defaults**, not in host_vars — a default that is only survivable because two hosts
   override it is what produced this incident. Redeploy with
   `ansible-playbook reviewers.yml -l <host> -t reviewbot`.

**Large PRs are partially reviewed, not skipped whole.** The diff is split into whole files
before the size cap is applied. Generated/vendored files and binaries by EXTENSION are
excluded without downgrading the verdict — those rules live in the role, not in the repo under
review, and a reviewer cannot vouch for a lockfile either way. Three exclusions DO cap the
verdict at `partial`, which never automerges: bytes that do not decode as UTF-8 (`non-utf8`),
a path that cannot be read (`unparsable path`), and git's own binary marker on a path the
extension rules would have read (`binary content` — one NUL inside `payload.sh` is enough to
produce it). All three triggers are bytes the PR author controls inside an otherwise reviewable
file, so leaving them at `clean` would let a PR quarantine its own payload and merge it unread.
A `binary content` section is first rebuilt from the two blobs (merge base and head, read
through the API) as a text diff, keeping git's header lines, with each NUL shown as `␀` and
CRLF normalised. When both sides are UTF-8 that way, each within `TEXTIFY_MAX_BYTES` (256 KiB) and
`TEXTIFY_MAX_LINES` (5000 lines), all rendered sides together within `TEXTIFY_TOTAL_BYTES` (1 MiB),
and a change remains after the normalisation, the file is reviewed like any other and named in the
prompt ("FILES SHOWN AS TEXT"), so it no longer caps the verdict. Anything else keeps the marker
and the cap; the raw intake bound applies to the rebuilt diff too. (llm-router#97: two raw NULs in a TypeScript string
literal made both bots cap every review of the PR.)
Prose shed largest-first for capacity caps the verdict the same way. Code is never truncated:
if the code alone is over the cap the review is skipped and the notice names the largest files
so the PR can be split. Paths git C-quotes (any non-ASCII byte, e.g. `"a/caf\303\251.py"`) are
decoded and reviewed normally, so an accented filename is not a self-exclusion vector.

Every filtered review carries a "Not reviewed" table above the model's summary, so a partial
review can never be mistaken for a full one. Verdicts are `clean | findings | partial |
skipped`; the merge gate is an allowlist requiring `clean` from every persona, so the three
others are non-merging by construction. Tune with `pr_reviewer_exclude_globs` /
`pr_reviewer_doc_globs` in the role — never from the repo under review, or a PR could exclude
its own payload.

**A backend overload is not an attempt.** Since 2026-10-14 a refusal the router reports as the
model's backend being overloaded (`server_is_overloaded`, `server_error`, or a stream cut before
any output; the router has already failed it over to its other accounts) is `UpstreamBusy`: it
parks nothing, descends no tier, and costs no ordinary or deadline attempt. The job waits on its
own counter (`jobs.busy_attempts`: 2, 4, 8, 16, 32, then 60 minutes between tries) and quarantines
only after `pr_reviewer_max_busy_retries` (10, about six hours) in a row, with the note `upstream
busy for N retries`. `journalctl -u reviewbot | grep 'upstream busy'` shows the waits;
`reviewbot_llm_upstream_busy_total` counts them. Before this, the 2026-10-14 OpenAI incident
("Degraded performance in Codex", 20-30 % refused for 3+ hours) walked every job through its 5
attempts in half an hour and quarantined it.

**Quarantine is now sticky by design.** `enqueue()` dedupes against `quarantined`, which is what
stops the reconciler re-queueing a hopeless job every 300 s forever (each round costs
`max_timeout_attempts` x `llm_timeout_s` of a single-threaded worker). A quarantined head is
therefore never retried on its own. Clear it either by pushing a new head — which retires the
row automatically — or explicitly:

```bash
sudo -u c4 python3 /usr/local/lib/reviewbot/reviewbot.py /etc/reviewbot/config.json \
  --requeue cchifor/platform 1067
```

That is safe for the `deadline exhausted` / `attempts exhausted` classes: `review_job()`
re-checks the Gitea marker before doing any work, so a review that actually landed costs one API
call rather than a second post.

It **refuses** the `ambiguous POST` class unless you add `--force`. The marker pre-check makes a
retry cheap, not idempotent: after a client-side POST timeout Gitea may still commit the original
request, and it can do so *after* the requeued worker checks for the marker and *before* it posts
its own — which double-posts the review. Open the PR in Gitea and confirm no review from that
persona is present at that head; only then use `--force`.

### Carried reviews and the fair queue

Both are on for both personas from the role defaults (`pr_reviewer_carry_clean_verdicts: true`,
`pr_reviewer_queue_policy: fair`; off in the code). Design and review record:
`plans/2026-11-12-reviewbot-carry-and-fair-queue-plan.md`.

**A review that says "Carried forward from <sha>" was not re-run.** When main is merged into a PR,
the new head's diff (Gitea's `.diff`, merge base vs head) is often byte-identical to the one the
persona already approved. If it is, and the persona's LATEST review of the PR is that clean one,
the persona posts `verdict=clean` (APPROVED) at the new head without the model. Never across a
binary section, a partial review, a later finding of its own (posted or not), or a reviewbot.py
deploy or exclusion/cap/guard config change — each PR's next head after one of those is read in
full once. The PR is not re-read against the new base: a semantic conflict with main is left to
CI, which runs on the new head and gates the merge. To force a real review, push a commit.
`reviewbot_reviews_carried_total` counts carries; `journalctl -u reviewbot | grep 'carry '` gives
the reason a head was not carried (`no clean review of an identical diff`, `latest review is
findings at ...`, `later review findings at ...`, `the diff has a binary section`, `check failed:
...`).

**The queue serves repositories round-robin.** The worker claims from the repository it served
least recently, then that repository's oldest eligible job, so one repo's backlog no longer holds
every other repo's PRs (2026-11-12: relay was 84% of 575 jobs/day and a platform PR waited behind
30 of them). Parks, `next_at`, quarantine and `--requeue` behave as before; a chunk-review job that
has bound its snapshot keeps the worker until it finishes. The rotation lives in `meta`
(`queue_served:<repo>`), so a restart keeps it. `queue: fair pick ...` journal lines and
`reviewbot_queue_fair_overrides_total` show when it served a repo FIFO would not have.

### When a PR is "skipped" (diff over the size cap)

A diff over `pr_reviewer_max_diff_bytes` (400 KB by default; 800 KB on the packaged reviewer hosts, set in
`ansible/group_vars/reviewers.yml`; a return to legacy or staged sets it back to 400000 first, and the role refuses
those modes above it) is not reviewed. Since 2026-09-06 the skip is
VISIBLE: the persona posts a COMMENT review ("Not reviewed: the diff at <head> is N bytes, over
this reviewer's cap...") carrying `verdict=skipped`. That marker dedupes the head like a real
review and keeps the automerge lane shut (merging needs `verdict=clean` from every persona), so
the PR shows *why* nothing landed. Before that, `review_job()` returned `done` with no Gitea
write and agentforge-platform#194 (480 KB) sat with no review at all, indistinguishable from an
outage. Fix on the PR side: split it, or mark generated/binary-ish files `-diff` in
`.gitattributes`. The cap is measured on the raw bytes of the `.diff` endpoint and the body is
decoded tolerantly — platform#1074 (a PDF corpus diffed as text) used to raise
`UnicodeDecodeError` before the cap was consulted and quarantined the job.

`ReviewbotQuarantined` fires on `reviewbot_quarantined_recent_jobs` (a 24 h window), not the
cumulative gauge — the cumulative one never falls for a PR that was closed rather than pushed
to, so alerting on it would latch on forever.

## Subagent routing (estate agents and the delegation policy)

Plan: `plans/2026-11-13-agent-subagent-model-routing-plan.md`. Role: `tasks/subagents.yml`, tag `subagents`.
Standard for repositories: [`docs/standards/agent-delegation.md`](../standards/agent-delegation.md).

**What is installed** for every user in `dev_worker_users`, when switched on:

- `~/.claude/agents/scout.md`: Haiku, effort `low`, tools `Read, Grep, Glob` only. Read-only searches whose raw
  output the main session will not reuse.
- `~/.claude/agents/bulk-worker.md`: Sonnet. One mechanical change across many files, with an exact rule and a
  check.
- A "Delegation" block in `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md` (marker `ANSIBLE MANAGED -
  delegation policy`): delegate rarely, never to verify your own work, and pass no per-call model or effort
  (a per-call value overrides the definition).
- `/usr/local/bin/agent-usage-report` on every worker, on or off: a read-only report of subagent launches and
  tokens by model from the user's transcripts. `agent-usage-report --days 7`, `--json` for the raw numbers.

Nothing is written to `managed-settings.json` or `settings.json`. There is no `CLAUDE_CODE_SUBAGENT_MODEL`, and
there must be no `CLAUDE_CODE_EFFORT_LEVEL` on a worker: it overrides every definition's `effort`. The main
session's model and effort stay each user's choice.

**Switches** (`defaults/main.yml`): `dev_worker_claude_subagents` (list of estate agents; `[]` removes them),
`dev_worker_delegation_policy_enabled`, and the Codex roles behind `dev_worker_codex_subagent_roles_enabled`
(off until the plan's Phase 0.3 spike passes). **The defaults are off for the fleet**: the daily converge below
applies the full role from `origin/main`, so a default that is on is a fleet rollout the next morning. The
canary, dev-worker-2, turns both on in `host_vars/dev-worker-2.yml` (from 2026-11-13, one weekly window).

**Managed files only.** An agent file is the role's when its frontmatter carries `# Managed by ansible (role:
dev_worker, subagent routing)`. Only those are replaced or removed; a user's own agent (dev-worker-2's
`pr-shepherd.md`) is never touched. Local edits to a managed file are overwritten on the next converge.

**Add an estate agent:** add `files/subagents/<name>.md` with the marker, `name: <name>`, a `description` of at
most 400 characters, `model` (`haiku`, `sonnet`, `opus`, `fable` or `inherit`) and, if needed, `effort`; add
`<name>` to `dev_worker_claude_subagents`; `tests/test-subagent-routing.sh` checks the frontmatter.

**A repository overrides an estate agent** with a project agent of the same name in its `.claude/agents/`
(project beats user, measured 2026-11-13). Do that only to specialise, and say why in the file.

**Verify on a worker** (`/agents` does not list agents or models in current builds):

```bash
agent-usage-report --days 1                              # launches by type, tokens by model, main vs subagent
ls ~/.claude/agents/                                     # scout.md, bulk-worker.md, plus the user's own
grep -c 'ANSIBLE MANAGED - delegation policy' ~/.claude/CLAUDE.md ~/.codex/AGENTS.md   # 2 each (BEGIN + END)
# one subagent's model and type: <project>/<session>/subagents/agent-<id>.jsonl (message.model) and .meta.json (agentType)
```

New sessions read the agents and the block; running sessions keep what they started with.

**Rollback:** for the canary, delete its two lines in `host_vars/dev-worker-2.yml`; for the fleet, set
`dev_worker_claude_subagents: []` and `dev_worker_delegation_policy_enabled: false`. Then
`ansible-playbook dev-workers.yml -l <host> -t subagents` (after `--check --diff`), or wait for the daily
converge. That removes the managed agent files and both blocks; nothing else holds state.

## Daily fleet converge (scheduled, GitOps-true)

Windows Task Scheduler task **ailab-fleet-converge** on the operator workstation runs
`scripts/fleet-converge-daily.sh` (staged at `~/.ailab-converge/` in WSL) daily at 06:35 workstation
time (GTB Standard Time: 04:35Z in winter, 03:35Z in summer; a run takes about 5 minutes):
it fetches + hard-resets a PRISTINE dedicated clone (`~/.ailab-converge/repo`, origin = Gitea) to
origin/main and converges every worker in the inventory at once, with no `--limit` or `serial`, so
whatever is merged to the `dev_worker` role is on all workers the next morning (full role everywhere; the dw6
`--skip-tags herdr` special case went with dev-worker-6's retirement on 2026-09-21). Never converge the fleet from a working checkout — the 2026-09-03
incident: an earlier ~06:05 job ran from the operator checkout (stale at Aug 31, on a
dirty WIP branch), reverting merged work every morning. That stale job's scheduler is
STILL UNLOCATED — the 06:35 run wins each morning regardless, but remove the old job when
found. Logs: `~/.ailab-converge/converge.log`.

## herdr pilot (dev-worker-4)

> dev-worker-6 was the second pilot host (managed takeover completed 2026-09-03) until its
> retirement on 2026-09-21; the pilot host is the VM that was dev-worker-5 (vmid 4205) — `dev-worker-4`
> on `.11` since the 2026-09-23 re-slot — fully role-managed.

[Herdr](https://herdr.dev/) — an agent-native terminal multiplexer — runs on dev-worker-4
**beside** tmux. This is an evaluation, not a migration: tmux keeps everything load-bearing (the
shared `main` session, ttyd/SSH parity, the `sessions` dashboard, resurrect/continuum reboot
persistence). Herdr adds the two things tmux cannot express: an attention queue over agent panes
(working / blocked / done / idle) and native conversation resume (`claude --resume <id>`) after a
server restart. The 2026-08-31 evaluation that led here concluded **keep tmux**: herdr's reboot
restore is shape-only (non-agent panes return as fresh shells), it has no selective-restore control
(the same collision class as the dev-worker-4 dashboard incident), and it is pre-1.0 from a
one-person company — so it gets one host, a memory cap, and a kill switch.

- **Enable/disable:** `dev_worker_enable_herdr` (default off; flipped only in
  `host_vars/dev-worker-4.yml`). Deploy with `just dev-workers`, or targeted (the explicit
  `ANSIBLE_CONFIG` matters — on WSL the world-writable `/mnt/c` CWD makes an implicit
  `ansible.cfg` silently ignored, which drops the inventory and "deploys" to zero hosts; same
  trap as the ci-runners runbook):
  `cd ansible && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" ansible-playbook dev-workers.yml -l dev-worker-4 -t herdr`.
  A `-t herdr` run needs an already-provisioned worker (it asserts `/workspace/c4` rather than
  creating it).
- **What it installs:** pinned static binary `/usr/local/bin/herdr-<version>` + `herdr` symlink
  (sha256-pinned in the tool manifest — upstream ships no checksum file, so a version bump must
  recompute the hash), an ansible-managed `~c4/.config/herdr/config.toml` (pane-history off:
  secrets; agent-resume on: the point of the pilot), the `herdr.service` system unit (runs
  `herdr server` headless as c4, memory-capped like agentforge), and the `herdr-pilot-reset` hatch.
- **Attach:** SSH in (you land in tmux `main` via the auto-attach) and run `herdr` in a pane — or
  bypass tmux entirely with `ssh -t c4@192.168.3.11 herdr` (a remote command runs a non-login
  shell, so the `/etc/profile.d` hook is never sourced; the hook itself fires for login shells
  with an SSH tty). **Prefix collision:** tmux and herdr both use `ctrl+b`; inside a tmux pane,
  `ctrl+b ctrl+b <key>` reaches herdr.
- **What to evaluate:** does the attention queue change how many parallel agents are comfortable;
  does `claude --resume` actually survive `systemctl restart herdr` and a VM reboot; how the TUI
  behaves inside tmux/ttyd; server memory over weeks (`systemctl status herdr` shows the cgroup).
- **Reset:** `sudo herdr-pilot-reset` — stops the server, wipes session state (`session.json`,
  `session-history.json`, `sessions/`), restarts clean, keeps `config.toml`. For when a restore
  goes bad (agents resumed in the wrong cwd and restores wedged on git discovery are both known
  upstream at 0.8.x).
- **Threat model:** herdr's control socket (`~c4/.config/herdr/herdr.sock`) accepts any process
  running as c4 — under the unified single-user model that is root-equivalent (c4 is a
  passwordless sudoer), the same trust boundary as the tmux server socket in `/tmp/tmux-*`. The
  0700 config dir keeps other Unix users out; it does not sandbox c4's own agents, which can
  drive panes and other agents through it.
- **Config is ansible-managed:** settings changed in herdr's TUI are written to `config.toml` and
  will be reverted — with a pane-killing server restart — on the next ansible run. Persist
  changes by editing `templates/herdr-config.toml.j2` instead.

### Conductor pattern (multi-agent orchestration on the pilot)

Herdr's payoff over "an agent in tmux" is a **conductor**: an interactive Claude Code session
in a herdr pane (`HERDR_ENV=1`) that plans, spawns, watches, and verifies worker agents
through the `herdr` CLI — and never implements. Codex-validated design (2026-09-01); the
cross-repo conventions (global ~2-Claude cap, worktree hygiene, gitea PRs)
live in the agentforge `AGENTS.md`.

- **Setup (ansible, `-t herdr`):** the claude+codex integrations
  (`~c4/.claude/hooks/herdr-agent-state.sh`, `~c4/.codex/herdr-agent-state.sh` — session
  identity for native resume; lifecycle detection stays HEURISTIC at 0.8.2) and the
  version-matched conductor skill (`~c4/.claude/skills/herdr/SKILL.md`, generated from
  `herdr --skill`).
- **Shape:** one workspace per feature-run, conductor in its root pane; one worktree
  workspace per worker — `herdr worktree create --workspace <run> --branch
  feat/<run>-<role> --base <SHA> --no-focus`, resolving `origin/main` to ONE sha shared by
  every worker. Start workers with `herdr agent start <role> --kind claude|codex --pane
  <id>`; mix providers — codex workers do not burn the Claude subscription.
- **Drive:** briefs as files in the worktree; `agent prompt <role> --wait --until idle
  --until done --until blocked` (all three — focusing a tab flips done→idle); workers write
  `reports/<role>.md` and commit explicit paths. `agent_prompt_stalled` means delivery
  UNCERTAIN — poll for artifacts, never resend blind.
- **Trust:** lifecycle state is a signal, never success. Verify report + `git -C <worktree>
  diff --stat` + S-tier checks via a plain `pane run`; on `blocked`, inspect with `agent
  read --source detection` / `agent explain` and escalate unclear dialogs via
  `notification show`. Workers run acceptEdits + the Bash sandbox; merge/push authority
  stays with the conductor; disable auto-memory for ephemeral workers (one shared project
  memory dir across worktrees leaks context between them).
- **Capacity:** plan for conductor + ONE active heavy worker — dw4's balloon can pin near
  the 4 GiB floor under node load, and a worker holds one compose stack at a time (the test-env
  pool that used to take PW-class runs off the worker was retired, ADR 0037).
- **Teardown:** `herdr worktree remove --workspace <ws>` only after verification (never
  `--force` first); keep briefs/reports out of product commits.
- **Upgrade:** bump the tool manifest's `herdr` `version` and `sha256` together (the role reads them as
  `dev_worker_herdr_version` and `dev_worker_herdr_sha256`; § "Tool manifest"). A herdr server
  restart kills every pane process (pre-1.0, no compatibility guarantee across versions), so treat
  a bump as a maintenance action on the pilot host, not a background refresh.
- **Rollback:** flip the toggle off (or delete `host_vars/dev-worker-4.yml`), then on the VM:
  `systemctl disable --now herdr`, remove `/usr/local/bin/herdr*`, `/usr/local/bin/herdr-pilot-reset`,
  `/etc/systemd/system/herdr.service`, and `~c4/.config/herdr/`. The role installs but — like the
  other optional features — never uninstalls.

## Pasting images and files into agents

The agents run on the worker, so a file has to exist **on the worker** before Claude Code or Codex can
use it. Every path below does the same two things: put the file in `/workspace/c4/pastes/` (0700,
aged out after 14 days by tmpfiles.d) and paste its **path** into the agent's pane as a bracketed
paste. A pasted image path becomes `[Image #N]` in both agents; a PDF/document path arrives as text
and the agent reads it (Claude's Read handles PDFs; `pdftotext` / `pandoc` are installed for Codex
and for DOCX/ODT). Measured 2026-09-28: **Codex only attaches when the paste holds exactly one path**,
so every tool here pastes one path per paste. Claude Code's own Ctrl+V cannot work remotely: it reads
the clipboard with xclip/wl-paste, which need a display on the worker.

**Web terminal (`https://dwN.chifor.me` or `https://192.168.0.N/`) — any device, both agents.**
Focus the agent's pane, then:
- **Ctrl+V** (Cmd+V on a Mac) with a screenshot or copied files on the clipboard,
- **drag and drop** files onto the terminal, or
- the **📎 button** (top right) — the reliable way on iPhone/iPad (Photos, Camera, Files).

Each file uploads (≤ 64 MB, one at a time), and its path is pasted into the focused pane followed
by a space. **Nothing sends Enter**: add your question and send it yourself. An upload that takes more
than 3 s is not pasted automatically (you may have switched panes meanwhile): its toast offers
**Paste path**. Plain-text pastes behave exactly as before. In the web terminal Ctrl+V is the
browser's paste; `^V` (literal-next) is not available there (it is over SSH). An expired Access session
shows "your login has expired — reload".

How it works (`ansible/roles/dev_worker`, tag `web-gate`, behind the gate in § "Remote access"):
Caddy serves ttyd's own page with `files/dw_paste.js` appended (spliced at converge from the running
ttyd; the converge fails if a ttyd upgrade stops exposing `window.term`), and routes `/_dw/upload` to
`dw-upload` (`files/dw_upload.py`, 127.0.0.1:7683, runs as c4, can write only the pastes directory):
strict `Content-Length` framing, the worker's own Origin + an `X-DW-Upload` header, a 2 GiB / 1000-file
directory quota reserved before reading, 0600 files published without ever replacing one. Each
converge proves it end to end through Caddy (the page carries the script; a foreign-Origin upload is
403; an own-page upload is stored, then deleted).

**SSH (Windows Terminal, macOS, Linux): Ctrl+Shift+V via `scripts/dw-paste/`.** Over SSH the terminal
itself handles the paste, so a screenshot arrives as the *laptop's* path (the Snipping Tool's
`…\ScreenClip\{GUID}.png`), which the worker cannot open. Install the helper for your OS once
(`scripts/dw-paste/README.md`: Windows = logon task + tray icon, macOS = Hammerspoon, Linux = a
desktop shortcut), then press **Ctrl+Shift+V** (Cmd+Shift+V on a Mac) in the agent's pane: the
clipboard image or files are scp'd to the pastes directory and each worker path is pasted with the
terminal's own (bracketed) paste, one per paste, never Enter; the clipboard is restored. Text and
non-dev-worker windows paste as before. The helper recognises a dev-worker window by the `[user@ip]`
marker the role's tmux puts in the terminal title (`#h [#{client_user}@192.168.0.N] #S:#W`; roll out a title
change with `-t tmux`).

**herdr remote attach (dev-worker-4).** Install herdr ≥ 0.8.2 on the workstation
(`powershell -ExecutionPolicy Bypass -c "irm https://herdr.dev/install.ps1 | iex"` — 0.8.2 is the
first stable with Windows `--remote`), attach with `herdr --remote ssh://c4@192.168.3.11`, copy a
screenshot, focus the agent's pane, press `ctrl+v`: herdr ships the PNG over the SSH connection
(16 MiB cap), stages it under `/tmp/herdr-clipboard-images-<uid>/` (0600; deleted when the client
disconnects and after 24 h — have the agent read it before detaching) and bracket-pastes the path. If
the terminal swallows `ctrl+v`, rebind `keys.remote_image_paste` in the **local**
`%APPDATA%\herdr\config.toml` (e.g. `"ctrl+alt+v"`).

**Claude only, no infrastructure: Remote Control.** Start the session with `claude --remote-control`
(or run `/remote-control` in a running one) and continue it from claude.ai/code or the Claude phone
app, which can attach photos and files directly (other files are downloaded to the worker and passed as
`@` references). Needs the claude.ai subscription login the workers already use; does nothing for
Codex; the transcript, attachments included, is stored at Anthropic — mind screenshots of credentials.

**Checks** (manual, on a dev-worker; not in CI — the runners have no Caddy/ttyd/Chromium):
- `PLAYWRIGHT_NODE_PATH=/workspace/c4/platform/tests/e2e/node_modules bash
  ansible/roles/dev_worker/tests/e2e-web-paste.sh` — a throwaway copy of the real stack (the role's
  Caddyfile template, ttyd, dw-upload, a private tmux pane) driven by Chromium: LAN login, the
  WebSocket, Ctrl+V, clipboard image, text, drag-and-drop order, paperclip, oversize refusal, no Enter.
  Run it after changing the gate, `dw_paste.js` or `dw_upload.py`, and after a ttyd bump.
- `bash ansible/roles/dev_worker/tests/check-agent-image-paste.sh` (per-agent trusted dirs via
  `CLAUDE_DIR` / `CODEX_DIR`) — does a bracketed-pasted image path still attach in both agents? Run it
  after agent upgrades: Claude self-updates and Codex is only a version floor. It reports NOT RUN
  instead of answering startup dialogs for you.

## Disk full (`/workspace` or `/`)

`/workspace` is its own disk (scsi1) and holds both the agents' worktrees and the docker/containerd
data-root, so it is the one that fills. At 100% the agent cannot start any command — cleanup
included — and has to ask for help. `/` (40 GB) fills too: `/tmp`, tool caches and anything agents
park in `$HOME` live there.

**Agent temp and caches live on `/workspace`** (since 2026-10-09, `tasks/agent_dirs.yml`): agents'
`TMPDIR` is `/workspace/<user>/.tmp` (aged 8h like `/tmp`; set by `/etc/profile.d/02-dev-worker-agent-tmp.sh`,
sourced from `~/.bashrc` for tmux/ttyd panes, and by the claude-job unit), and `~/.cache` and `~/.npm`
are symlinks to `/workspace/<user>/.cache` and `.npm`, so every tool's default cache lands there.
System `/tmp` stays on `/`. An agent started before the rollout keeps `/tmp` until it is restarted.
`sudo -u <user> agent-dirs-migrate <home> /workspace/<user>` re-runs the move (it skips while a
process of that user uses the caches, checked again right before each switch). A tool that starts
in the instant between that check and the switch keeps its files: the old tree stays as
`~/.cache.pre-workspace` ("kept … still in use") and a later run removes it once nothing uses it.

**Alerts and what to do** (`kubernetes/apps/infrastructure/monitoring/dev-workers-rules.yaml`; the
hardening plan behind them: `plans/2026-10-09-dev-worker-disk-hardening-plan.md`):

| Alert | Means | First move |
|---|---|---|
| `DevWorkerDiskLow` (warning) | under 15% free for 30m, from node_exporter alone — fires whatever state the guard is in | `journalctl -u dev-worker-disk-guard -n 60` (what it ran; if exhausted, the "largest under" lines) |
| `DevWorkerDiskFilling` (critical) | under 12% free for 15m, so little headroom is left (`DevWorkerDiskTimeToFull` is the trend estimate). Routed to the operators' ntfy topic `ailab-alerts-low`, not the owner's phone | as above, now |
| `DevWorkerDiskCritical` (critical, **the owner's phone**, topic `ailab-alerts`) | under 5% free for 5m on `/` or `/workspace`, and the guard has not brought it back | `journalctl -u dev-worker-disk-guard -n 60`, then free space by hand (steps below); at 100% the agent cannot run any command, cleanup included |
| `DevWorkerDiskTimeToFull` (warning) | under 25% free and the last 6h's trend reaches zero within 12h; replayed over 15 days it warned before 39 of 41 real <5% episodes, median ~70 min ahead | `sudo du -xh --max-depth=2 <mount> \| sort -rh \| head`, `docker system df` |
| `DevWorkerInodesLow` (warning) | under 10% (or 200k) free inodes — the guard does not react to inodes | `sudo du -x --inodes --max-depth=3 <mount> \| sort -rn \| head` |
| `DevWorkerDiskGuardExhausted{mountpoint}` | the guard ran every step and that fs is still under 15%: what is left is outside what it may delete | ask the agent's owner; move bulk data to the NAS (below); grow the disk |
| `DevWorkerDiskGuardDeferred{reason}` | docker reclaim held off for 1h+ by a busy docker client or another cleanup's lock | `journalctl -u dev-worker-disk-guard \| grep deferred` names it; stop a stuck pull/build |
| `DevWorkerDirGrowing{dir}` (warning) | a top-level directory of a user's `/workspace` or `/home` root grew > 15 GB in 24h (hourly `disk-report`; no growth series in a worker's first ~19h) | ask the agent's owner; `sudo jq . /var/lib/dev-worker-disk-report/latest.json` has the depth-2 listing |
| `DevWorkerUnownedDataLarge{dir}` (warning) | a top-level directory that is not a git checkout, cache or tmp dir holds > 20 GB for 1h — nothing reclaims it; a directory kept knowingly by an `OWNER.json` (below) is exempt | ask for its owner and lifetime: delete, `/workspace/archive`, the NAS (below), or keep it knowingly with an `OWNER.json` |
| `DevWorkerKeptDataExpired{dir,owner}` (warning) | a directory kept by its `OWNER.json` still holds > 20 GB 1h after its `keep_until` | ask the named owner: delete, archive, or extend `keep_until` |
| `DevWorkerDataKept{dir,owner}` (warning, 3h) | a new or changed `OWNER.json` keep - the one notice an exemption gets | confirm a human agreed; if not, delete the `OWNER.json` |
| `DevWorkerDiskReportStale` / `Missing` | no run in which every root scanned for 3h (a du over its 10 min budget, or one that fails, marks a scan incomplete; each root keeps its own last good values) / a worker that never completed one | `journalctl -u dev-worker-disk-report -n 30` |
| `DevWorkerDiskGuardFailing` / `Stale` / `StateUnknown` | the guard itself is broken: a step exits non-zero, no heartbeat 30m / no completed run 3h, or no readable `/var/lib/dev-worker-disk-guard/state.json` | `systemctl status dev-worker-disk-guard.service`, then the journal |

**Keeping unowned data knowingly (`OWNER.json`, 2026-10-26).** Put a file at the top of the directory
the alert names (a top-level entry of a user's root, or an unowned child of a grouping dir such as
`wt/dump`), as the data's owner and after they agree:
```json
{"owner": "trueswarm ownership-validation", "keep_until": "2027-01-31", "reason": "S6 evidence until the write-up"}
```
- `keep_until`: `YYYY-MM-DD` keeps through that whole day (UTC); an ISO datetime is taken as given. At most
  183 days ahead - a longer promise is a decision to archive it.
- **Seen, not prevented.** The agent that made the data can write the file too (c4 has sudo), so every new
  or changed keep raises `DevWorkerDataKept` once (it fires for 3h and clears itself). If nobody agreed to
  keep it, delete the `OWNER.json`.
- A single large FILE (or a symlinked entry) cannot carry an `OWNER.json`: move it into a directory that has one.
- disk-report (hourly) then exports `dev_worker_dir_kept_until_seconds{dir,owner}`, `DevWorkerUnownedDataLarge`
  stops naming it, and `DevWorkerKeptDataExpired` names the owner once `keep_until` passes.
- Only `owner` and `keep_until` leave the file. disk-report runs as root over agent-writable trees, so a symlink,
  a FIFO, a file over 4 KB, bad JSON or a missing field is INVALID: `dev_worker_dir_owner_file_invalid{dir} 1`,
  never honoured, and the unowned-data alert keeps firing.
- Nothing writes these files for you; deciding to keep data is the owner's call.

Exhausted and Failing come from the guard's last COMPLETED run (state file above), carried by every
heartbeat of the next one. Until 2026-10-09 each run's first heartbeat reset them to 0, so on a worker
whose ladder outlasted one scrape the alerts never held their `for:` (dev-worker-3: 33 firing samples
in ~100 exhausted hours).

**Automatic, under pressure: `dev-worker-disk-guard`** (`ansible/roles/dev_worker/files/disk-guard`,
timer every 5 min, since 2026-10-06). When `/` or `/workspace` is under 15% free it walks a ladder —
unused build cache → unreferenced anonymous volumes → stopped non-compose containers (>24h) and
images unused 3+ days → npm downloads older than 7 days → merged idle worktrees → deps of worktrees idle 3+
days — and stops at 25%.
Each step runs only while its own filesystem is still short (a full `/` searches `/home` only, never
costs `/workspace` a worktree). Docker steps wait while a docker client is building/pulling, or has
been starting a container for <10 min (a prune's containerd GC kills in-flight pulls, measured on the
CI runners), unless the disk is under 5%. Compose stacks,
named volumes, source, git state and untracked files are never touched. `journalctl -u
dev-worker-disk-guard`, `disk-guard --dry-run`; metrics `dev_worker_disk_guard_*` (textfile),
alerts `DevWorkerDiskGuardExhausted` (ladder ran cleanly, still low: live work — a human decides),
`DevWorkerDiskGuardFailing` (steps exit non-zero: the guard itself needs fixing) and
`DevWorkerDiskGuardStale`. Thresholds: `dev_worker_disk_guard_*` in the role defaults. Why it
exists: every reclaim before it ran on a calendar, and dev-worker-3's /workspace refilled from 95%
to 100% within a day on 2026-10-06 (180 anonymous postgres volumes created on 10-04 alone).
Agents are told the same rules (`docker run --rm`, `docker rm -v`, `compose down -v`) in a managed
block of `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`.

Since 2026-10-09 the guard also:
- **prunes old codex daemon releases** when `/` is low (step 0), for each `/home/*` user: `~/.codex/packages/app-server-daemon/releases/<ver>`,
  ~425 MB per auto-update and never pruned by codex (dev-worker-4 had 11, 4.5 GB). It keeps `current`,
  the version in `auto-update-version`, any release a running process executes from and any touched
  within the hour, skips a home whose `install.lock` an installer holds, and stops if `current`
  moves mid-prune.
- **caps the agents' archive dir** `/workspace/archive` (`dev_worker_archive_dir`,
  `dev_worker_archive_max_gb`, default 20 GB) on every run, low disk or not: the entry that changed
  least recently (newest mtime or ctime anywhere in it, so a `mv` in counts as new) goes first, never
  one changed within the hour. The agent guide tells agents to keep evidence there, one item per
  entry, and never to park bulk data in `$HOME` (`/` is the 40 GB OS disk). `DevWorkerArchiveOverCap`
  fires when it stays over the cap for 2h.
- names the filesystem that is still low when it ends **EXHAUSTED**, and logs its largest
  directories (`largest under …`, du depth 2) once an hour per filesystem.

Since 2026-12-17 it also trims npm's download cache, for each `/home/<user>` (`~/.npm/_cacache`):
- **Why:** npm never expires it. dev-worker-1 fell to 3.5% free and the guard reported EXHAUSTED while 10 GB of old
  downloads sat there. What had filled the disk was 17 merged worktrees (20 GB) and one e2e stack within a day.
- **Removes** index entries older than `dev_worker_disk_guard_npm_cache_days` (7), counted from when npm last fetched or
  revalidated them. To npm such a package is just not cached. Then npm's own cache verify deletes the downloads that no
  entry names. At most once an hour, as the user, and only on a cache that belongs to that user.
- **Waits** while an npm that can see this cache is running, because the verify also empties the cache's `tmp/`. An
  attached `npm run`/`npx` counts for its first hour, an npm that cannot be inspected always. The step is then deferred
  (`reason="npm-busy"`) and the next tick retries; that wait never hides EXHAUSTED. An install that starts during the
  step itself (seconds) is not protected.
- **Fails loudly** if a later npm moves the cache library it uses (`<npm>/node_modules/cacache`):
  `DevWorkerDiskGuardFailing`.
- **Not covered:** uv's cache (`~/.cache/uv`) and caches an agent keeps elsewhere (`~/.cache/test-runner`). By hand, as
  the user: `uv cache prune`.

Since 2026-11-12 (`plans/2026-11-12-dev-worker-cleanup-gc-reflog-and-link-guard-plan.md`), the worktree
and deps steps (`cleanup --worktrees` / `--deps`):
- **judge idleness by reflog ENTRIES, not the reflog file.** `git gc` runs `git reflog expire --all`,
  which rewrites every linked worktree's `logs/HEAD` at once. On dev-worker-3, 282 relay worktrees
  carried the repack's second, so nothing was ever idle and the guard reported EXHAUSTED for 7 h while
  10.9 GB of build output sat in idle worktrees.
- **never remove what another tree symlinks into.** Agents share `node_modules` (whole or per package)
  and `target/` between worktrees by symlink. One hand-run removal of such a source left 4,793 links
  dangling. When there is a candidate, `cleanup` takes an inventory of every link under `/workspace`
  and `/home` (always both, whatever `--deps-roots` says), and checks again right before each removal.
  - A linked candidate is reported as `Not touching <dir>: linked from N path(s), e.g. <link>` or
    `Kept worktree <path> — linked from …`.
  - The last line of every run counts them: `Linked from other trees, not removed: …`.
  - `Link inventory: N links (Xs)` gives its cost: seconds when warm, a few minutes cold.
  - A consumer that names a dir by path in a file or a command is not protected.
  - If the inventory cannot be completed, `cleanup` removes nothing from these two steps and exits 1.
    The guard then counts a failed step (`DevWorkerDiskGuardFailing`), not EXHAUSTED.
    `journalctl -u dev-worker-disk-guard | grep "link inventory incomplete"` names the path.
- **Repair a removal that broke a consumer:** `npm ci` (or `cargo build`) in the dir's worktree from its
  unchanged lockfile, using the agent's own toolchain (`/workspace/c4/.cache/node*`). For a worktree:
  `git worktree add <path> <branch>` from the main clone.

Every reclaim entrypoint shares one lock, `/run/lock/dev-worker-cleanup.lock` (`cleanup`, the
guard's docker prunes through `flock -n`, the daily buildx/volume unit through `flock -w 900`): a
held lock defers a step, it never runs two prunes at once. Each daily docker prune runs through
`disk-guard --run-when-docker-idle 3600 -- <prune>`: the lock and an idle docker are checked together
right before it starts, retried for up to an hour, then the prune is skipped; BuildKit's GC holds the
build cache meanwhile. Under sustained pressure the guard's
all-cache `builder prune -af` runs at most hourly, under 5% free too; the ticks in between prune to
the BuildKit GC target (`--max-used-space`/`--min-free-space`/`--reserved-space` from
`dev_worker_buildkit_gc_*`), which below 20 GB free leaves only the 2 GB most recently used cache.
A step that runs long keeps the heartbeat fresh (rewritten every minute).

Removals the guard makes itself (codex releases, archive entries) run `rm -rf` as the owner of the
entry, never as root: a root-owned archive entry is left alone ("could not remove"), and a codex
install reached through a symlink is skipped. An archive scan over 120 s removes nothing that run and
sets `dev_worker_disk_guard_archive_scan_timeout` (same alert).

What reclaims it by hand, safest first (`cleanup` is the role's tool, `ansible/roles/dev_worker/files/cleanup`):

1. `sudo cleanup --no-docker --deps --dry-run`, then without `--dry-run` — node_modules, `.venv`
   (with `pyvenv.cfg`) and Rust `target` (beside a `Cargo.toml`) in git worktrees under `/workspace`
   and `/home` idle for 14+ days (`--deps-days N`). Never source, git state or untracked files; a
   worktree any process or running container is using is skipped, as is a dep dir holding a `.git`
   or a mount. This was ~42 GB per worker on 2026-10-01. The `dev-worker-deps-prune` timer runs it
   daily at ~03:30 (`journalctl -u dev-worker-deps-prune`; disable with
   `dev_worker_deps_prune_enabled: false`).
2. `sudo cleanup --no-docker --worktrees --dry-run`, then without `--dry-run` — whole **linked**
   worktrees (`.git` is a file; main clones and submodules are never touched) that hold nothing git
   does not already have, and either
   - **merged**: idle 3+ days (`--merged-days`) and merging HEAD into a network remote's default
     branch would not change it — squash merges count; or
   - **stale**: idle 30+ days (`--worktree-days`) and HEAD is on a network remote's branch.

   "Nothing to lose" means: no changes, no untracked files, no assume-unchanged/skip-worktree
   entries, no merge/rebase/cherry-pick/bisect in progress, no worktree-private refs, not locked,
   not shallow, no nested checkout, no file modified within the idle window (dependency dirs
   included), no process, mount or container (running or stopped, compose working dir included)
   using it, and only regenerable ignored files (node_modules, .venv, build/dist/out, coverage and
   test output, caches — the `DISPOSABLE` list in the tool). A `.env` or any other ignored file
   keeps the worktree. Remotes count only with a network URL (`https`, `ssh`, `git@host:`), and
   only as of their last fetch: no network call is made.

   Removal is `git worktree remove` without `--force`, run as the worktree's owner (never root), so
   git refuses anything dirty a second time. **What survives:** branch refs and everything on the
   forge. **What does not:** the working copy, its regenerable ignored files, and the worktree's
   HEAD reflog — commits only that reflog referenced (an earlier detached HEAD, a pre-rebase state)
   become unreachable and are eventually garbage-collected; and anything written into the worktree
   during the seconds of the removal itself, after the last check (accepted). To keep a worktree,
   `git worktree lock <path>` before the run. Worktrees idle 30+ days that do not qualify are printed
   as `Kept worktree … — <reason>`: that list is the owner's to settle. The `dev-worker-deps-prune`
   timer runs this step first (`journalctl -u dev-worker-deps-prune`); `dev_worker_worktree_prune_mode`
   is `remove` since 2026-10-06 (`report` = log the plan only, as it did from 10-02; `off` skips it). Assumes one rootful dockerd per worker and no rootless container runtime.
3. `cleanup --dry-run`, then `cleanup` — docker: stale compose stacks, old stopped containers,
   unused images and anonymous volumes, build cache beyond 10 GB. `--caches` adds npm/uv/Playwright.
   The `docker-buildx-prune` timer prunes the build cache toward 20 GB daily (weekly until
   2026-10-02, which let dev-worker-1 reach 38 GB). It is a best-effort target, not a hard cap:
   records still in use are kept. The same unit then runs `docker volume prune -f --filter
   label=com.docker.volume.anonymous` — anonymous volumes no container references; named volumes
   are never touched (`dev_worker_anon_volume_prune: false` turns it off). Before 2026-10-06 nothing
   reaped them: test loops that `docker rm` a postgres container without `-v` left one PGDATA volume
   per run, and dev-worker-3 hit 100% with 240 of them (12.1 GB).
4. What is left is live work: `du -xh --max-depth=2 /workspace | sort -rh | head` (and on `/`,
   `sudo du -xh --max-depth=2 / | sort -rh | head`: look in `$HOME`). Agent-made archives
   are the usual suspect: on 2026-10-09 dev-worker-3 had ~50 GB of `.tar.zst` "qualification
   archives" and evidence trees (whole worktree snapshots, kept under a "no artifact deletion" rule
   the agent gave itself), 9 GB of them moved into `$HOME` on `/`. Ask the agent's owner before
   deleting anything there; to keep it, move it to the NAS (below).

**Moving agent data to the NAS.** The QNAP export (`pve-nfs`) is reachable only from the storage
networks, so dev-workers cannot mount it; relay through a Proxmox host, which mounts it at
`/mnt/pve/qnap-nfs`. From a workstation with SSH to both (pipes the stream through it, ~90 MB/s):

```sh
ssh c4@<worker> 'tar -C / --numeric-owner -cf - <paths relative to /> | zstd -T2 -3 -q | tee >(sha256sum >/tmp/offload.sha256)' \
  | ssh root@<pve-host> 'mkdir -p /mnt/pve/qnap-nfs/dev-worker-archives/<worker> && cat > /mnt/pve/qnap-nfs/dev-worker-archives/<worker>/<name>.tar.zst'
```

Then, before deleting anything on the worker: the stream's sha256 must equal the file's on the NAS;
extract it into a scratch directory on the NAS and compare a per-file manifest (path, type, mode,
size, sha256, symlink target) with one taken of the source; delete on the worker only files whose
inode, size and mtime still match the source manifest, and directories only once empty. Leave a
`MOVED-TO-NAS.md` where the data was. dev-worker-3's 2026-10-09 move:
`dev-worker-archives/dev-worker-3/forge-archives-20261009.tar.zst` (50.7 GB; restore with
`zstd -dc … | tar -C <dir> --numeric-owner -xpf -`).

Build cache is bounded continuously by BuildKit's own GC (`builder.gc` in `/etc/docker/daemon.json`,
`dev_worker_buildkit_gc_*`: max 20 GB, yields when /workspace is under 15% free); check it with
`docker buildx inspect default` (GC Policy rules). Before 2026-10-09 the GC ran on docker's
disk-size defaults — 93 GiB max on these disks — and only the daily prune held it near 20 GB.

If the disk is at 100%, `docker builder prune -af` is the quickest few GB to get the agent moving
again (build cache only; nothing running depends on it), then `docker volume prune -f --filter
label=com.docker.volume.anonymous` (unreferenced anonymous volumes; check
`docker system df` → Local Volumes RECLAIMABLE first).

**Growing one worker's `/workspace`.** `dev_worker_workspace_gb` (128) is shared, so raising it grows
every worker without an override. Set `workspace_gb` on that worker's `dev_worker_nodes` entry
instead. Grow only: a plan fails if an override is below the shared size, but it does not catch
lowering an override or removing one, so compare with the live size (`qm config <vmid>`).
Before resizing, check the host's `local-lvm` thin pool: `pvesm status`,
and `lvs` for data%/metadata% plus the sum of the thin volumes' sizes against the pool.

1. On the host, `qm resize <vmid> scsi1 <N>G`. This grow is online and needed no reboot. A
   `just dev-workers-apply <name>` of the same size change was NOT tested on a running worker, so don't
   count on it being reboot-free; use `qm resize`, then the plan in step 3.
2. In the guest, confirm the device first. `findmnt -no SOURCE,FSTYPE /workspace` must name a whole
   disk with ext4: the role's `dev_worker_workspace_device`, `/dev/sdb`. `lsblk <dev>` must show the
   new size and no partitions. Then run `sudo resize2fs <dev>`. The ext4 sits on the whole disk, so
   there is no `growpart`.
3. Check `df -h /workspace` and `qm config <vmid>`, and run a plan that shows no changes.

dev-worker-2 went 128 → 225 GiB this way on 2026-12-20.

## Daily trim (`dev_worker_fstrim`, tag `fstrim`)

Both disks of a worker (`/` and `/workspace`) are thin LVs on its host's `local-lvm`, `discard=on`, on the
host's one QLC NVMe, shared with its CI runners, agent node and LXCs (the Talos control planes' disks moved to
`qnap-nfs` on 2026-11-20, ADR 0043). Ubuntu's weekly `fstrim.timer` left the freed space allocated for up to
a week, about 194 GiB across the four workers on 2026-11-20, and then trimmed a week's worth in one burst on
that drive. The role (`tasks/fstrim.yml`) replaces it with a daily, chunked trim:

- `/usr/local/sbin/node-fstrim` is `kubernetes/apps/node-fstrim/node-fstrim.sh`, the Talos node trim's
  script (one file for both). `dev-worker-fstrim.timer` runs it in the worker's slot on
  `dev_worker_fstrim_mounts` (`/workspace` then `/`).
  - It trims 4 GiB chunks with `-m 64K`. It waits while the VM's IO pressure is above 45 % (gives up
    after 3 min: exit 3) and rests as long as each chunk took.
  - No chunk starts after 5 min unless it can end by then, and a pressure wait ends there too. A cut-short
    night is continued by the next one at the cursor in `/var/lib/node-fstrim` (the unit's `StateDirectory`).
    A cut-short night fails with exit 9 once a mount has had no complete pass for 7 days.
  - `touch /run/node-fstrim.stop` stops it before its next chunk.
- The stock `fstrim.timer` is stopped and masked while this is on (stopped first: masking a running timer makes
  systemd fail it, and the worker shows `degraded`).
- `dev_worker_root_nodiscard` drops the online `discard` option from the root fstab entry and remounts `/`
  `nodiscard`, live. The regexes are the CI runners' (`gitea_runner_root_nodiscard`), and the fstab is backed
  up. Under `discard`, ext4 frees small, scattered extents online that cannot free whole 64 KiB thin
  chunks, and it never clears a group's "trimmed" flag, so a later fstrim of `/` trims 0 bytes. A remount
  does not clear flags already set; **the worker's next reboot does, once**. The regexes only know the cloud
  image's `LABEL=cloudimg-rootfs` line, so the converge reads the root entry back and fails if it still has
  `discard` (a `UUID=` entry, say), rather than let it come back at the next boot.
- The beacon is `node_fstrim.prom` in node_exporter's textfile dir: the run's reason, per-mount bytes and
  completion, and the last complete success. The role writes `dev_worker_fstrim_enabled 1` next to it.
- **Alert:** `DevWorkerTrimNotSucceeding` (`kubernetes/apps/infrastructure/monitoring/thin-pool-rules.yaml`,
  job `dev-worker-node`) fires on a worker with that marker when no run has completed for 50 h, counted from
  the marker's mtime on a new install. That covers a timer that stopped firing, and nights that keep failing or
  ending partial (they fail with exit 9 after 7 days). The first passes over a long-untrimmed disk can take
  more than one night: if it fires in the first days, the beacon's `reason` says whether the slot ran out.
- **Moving a slot** takes effect at the converge, and never starts a trim. systemd plans a loaded timer from
  when it last fired (or was started), at every reload and every start, so a new slot that has already passed
  today is due at once: 00:30 -> 00:42 converged at 06:35 would trim at 06:35. A bare reload, a stop + start and a
  restart all do that (measured on systemd 255). So the role stops and disables the timer before it rewrites it:
  systemd drops the unit, and when the role enables and starts it again it plans from now. Do not move a slot
  by hand with `systemctl restart`.

**Slots (UTC, daily), one worker at a time, 12 min each (unit worst case 11 min):**

| Worker | Host | Slot |
|---|---|---|
| dev-worker-1 | ai-node1 | 00:30 |
| dev-worker-2 | ai-node2 | 00:42 |
| dev-worker-3 | ai-node1 | 01:15 |
| dev-worker-4 | ai-node2 | 01:27 |

The slots keep clear of the 00:00 runner-trim start and infra-pg dump, talos-backup at 01:00, and Velero at
02:00. `scripts/tests/test_dev_worker_fstrim.py` (script-tests) checks the slots, the timeouts, the settings,
and the fstab regexes, which must equal gitea_runner's.
The CI runners' in-guest trims (ci-runners.md, "Thin-pool trim") run on the same hosts at these times. The
pressure wait is a partial guard, not an interlock: the same residual risk as the runners' own.

**Opt-in per worker.** The role default is off. The daily fleet converge applies the role from main to
every worker at 06:35, so each worker's host_vars turns both switches on with its slot. Rollout, one
worker at a time:

```bash
cd ansible && export ANSIBLE_CONFIG="$(pwd)/ansible.cfg"
ansible-playbook dev-workers.yml -l dev-worker-2 -t fstrim --check --diff   # fstab diff, units, the stock timer masked
ansible-playbook dev-workers.yml -l dev-worker-2 -t fstrim                  # then again: changed=0
ssh c4@192.168.3.9 'systemctl list-timers dev-worker-fstrim.timer fstrim.timer; findmnt -no OPTIONS /'
# after its first night:
ssh c4@192.168.3.9 'journalctl -u dev-worker-fstrim --since -1d --no-pager | tail; cat /var/lib/prometheus/node-exporter/node_fstrim.prom'
```

Kill switch: set `dev_worker_fstrim_enabled: false` in the worker's host_vars and converge with `--tags fstrim`.
This removes the unit, the script, the state and the metrics, unmasks and starts the stock weekly timer, and only
then removes `/etc/default/dev-worker-fstrim`. That file marks the worker as having had the daily trim, so a
takedown interrupted part-way is finished by the next converge.
Before it starts the stock timer, the role sets that timer's stamp (`/var/lib/systemd/timers/stamp-fstrim.timer`)
to now. The stock timer is `Persistent=true`: started with the stamp from before it was masked, weeks old, its
run is overdue, and systemd schedules an overdue run at the boot plus its 100 min random delay. On a worker up
for longer than that, it runs at once: a full trim of `/` and `/workspace` in one burst, at whatever time the
converge runs. With the new stamp, its first run is the next weekly boundary (Monday 00:00, plus up to 100 min).
Check with `systemctl list-timers fstrim.timer`.
`dev_worker_root_nodiscard: false` leaves fstab as it is; it does not put `discard` back.

Tests: `scripts/tests/test_dev_worker_fstrim.py`, the script's own suites (`scripts/tests/test-node-fstrim.sh`;
the real-kernel `scripts/tests/test-node-fstrim-kernel-docker.sh`), and the manual Docker converge
`bash ansible/roles/dev_worker/tests/test-fstrim-converge-docker.sh`. The converge runs on Ubuntu 24.04 with
systemd. It covers `--check`, the fstab edit, idempotence, a real trim of a loop-backed ext4 `/workspace`, new
slots (for a timer that has not fired yet and for one that has, and a slot ahead that then fires), refused
settings and disable. Controls show the hazards are real on that systemd: a bare reload starts a scratch timer
whose new slot has passed (in both cases), and the stock timer started with a 30-day-old stamp runs at once.
The role's slot changes and kill switch start nothing. The alert's fixtures are in `thin-pool-rules.test.yaml`
(`scripts/rules-lint.sh`).

## Tool manifest (`files/tool-manifest.json`) and `tools-parity.py`

`ansible/roles/dev_worker/files/tool-manifest.json` is the one list of the third-party tools the role installs.
Each entry gives the task file, how the tool is installed (an apt package, a pinned download and its checksum,
an npm package, rustup, a TPM plugin, the `openbao_agent` role), the pin and how to match it (`exact`, `floor`,
`minor`, `major`, `any`), whether every fleet worker has it (`required`, from the role defaults and
`group_vars/dev_workers.yml`; the herdr pilot, restic and cloudflared are optional), and a probe that prints the
version. The role reads it: `defaults/main.yml` takes every version, checksum and npm package, and the base,
toolchain and Docker apt lists, from the manifest. A bump is one edit there, and the daily converge carries it
to every worker. A `dev_worker_*_version` in host_vars or group_vars still overrides it. The download URLs stay
in the tasks; the manifest's `url` (with `{version}`) is what the tests compare them with. Two other consumers
read the same file: the fleet guest image (relay#1027) installs from it, and `scripts/tools-parity.py` checks a
machine against it. Playwright is not in it, because the role does not install it (agents fetch it at run time;
the manifest's `not_installed` says so).

**Check a machine.** Run it as `c4`, from a checkout of this repo:

```bash
python3 scripts/tools-parity.py --check                  # one line per tool; exit 1 if any line fails
python3 scripts/tools-parity.py --check --require herdr  # dev-worker-4, the herdr pilot
python3 scripts/tools-parity.py --list                   # the manifest's tool names
```

Each line gives the tool, present or absent, the version found, what the manifest asks for, and ok or fail. An
optional tool may be absent, but if it is present at the wrong version, the line fails. `--skip NAME` leaves out
a part of the role that a machine does not take (for example `rust` and `cargo` with
`dev_worker_install_toolchains: false`). The script works offline, reads only, and needs nothing beyond the
Python standard library. It runs each tool's own version command from `/` with a minimal environment (PATH with
the tool's own directory first, HOME, a C locale, plus the probe's fixed `env` from the manifest, such as
rustup's `RUSTUP_HOME=/opt/rust/rustup`), and the Python probes use `python3 -I`, so a module in your checkout
never answers for an installed package. It prints only the version it extracts: never a command's output, never
an environment value. A malformed manifest exits 2 before anything runs.

**Change a tool.** Edit its manifest entry, and its task as well if the tool or its URL is new.
`scripts/tests/test_dev_worker_tool_manifest.py` fails until the two agree. It checks that every install site in
the role's task files is an entry for that file and that every entry has one. It also checks that the URLs,
checksums and npm versions are the manifest's, that no pin is repeated in the defaults or the tasks, that `when`
and `required` match `tasks/main.yml` and the fleet's variables, and it runs the checker's pass and fail paths on
a fake machine. A new tool with a version command also needs a sample output line in that test's `SAMPLES`.
`ansible/roles/dev_worker/tests/test-tool-manifest.sh` runs under real Ansible: the lookup resolves in the role
and in the `openbao_agent` import, `daemon.json` comes out right, and the pool check below works. To show that a
role refactor changes nothing for the live workers, render the role from main and from the branch, and compare:

```bash
mkdir /tmp/base && git archive origin/main ansible/roles/dev_worker ansible/roles/openbao_agent | tar -x -C /tmp/base
BASE_ROLES=/tmp/base/ansible/roles bash ansible/roles/dev_worker/tests/test-tool-manifest.sh
```

`tests/render-role.py` renders every task, loop item and template of the role offline, for the defaults and for
the fleet's variables (dev-worker-3 and dev-worker-4). Section [D] fails on any change other than an added
variable or an added task that renders nothing.

**Docker address pools.** `dev_worker_docker_address_pools` (default `[]`) writes dockerd's
`default-address-pools`. The fleet guest sets `[{base: 10.251.0.0/16, size: 24}]`. With `[]`, `daemon.json` is the
same file as before the variable existed. `tasks/docker.yml` refuses an entry that is not `{base, size}`, or one
that overlaps `dev_worker_docker_pool_forbidden_cidrs` (`vars/main.yml`: the LAN, `192.168.0.0/23`), because a
Docker network there cuts every container off the LAN. A change reaches dockerd the way any `daemon.json` change
does (`tasks/docker.yml`): at the weekly docker restart, or at once with `-t docker_daemon -e
dev_worker_docker_restart_on_config_change=true`. Networks that already exist keep their subnets; only new
networks are drawn from the pool.

## Verify

- `/workspace` mounted: `mountpoint -q /workspace && echo ok`
- tools: `python3 scripts/tools-parity.py --check` from a checkout prints `0 failed` (§ "Tool manifest")
- docker: `docker run --rm hello-world`
- tmux: `tmux ls` shows `main`; the dashboard is the `sessions` session (`claude-dashboard`)
- ttyd: `https://dwN.chifor.me` (CF Access login) from anywhere, or `https://192.168.0.N/` on
  the LAN (trust the Caddy local-CA cert, then the `c4` web login) — see § "Remote access"
- metrics: `curl -s localhost:9100/metrics | head`
- agents (both `c4` + `claude-agent`): `which claude codex` resolve under `~/.npm-global/bin`;
  `claude --version`, `codex --version`; `getfacl ~/.claude ~/.codex` shows c4 `rx`
- persistence: start a tmux pane, reboot the VM, confirm tmux-continuum restored the session
- dashboard layout: `tmux list-windows -t sessions -F '#{window_name}'` must be exactly
  `home system jobs github docker cluster cheats` — see the dashboard/resurrect note below
- **memory watch:** node_exporter `node_memory_MemAvailable` + `node_pressure_*`. The 4 GiB
  balloon floor (12 GiB on dw1/dw4) guarantees each guest's idle working set; a busy worker inflates
  toward its ceiling (16 GiB) when the node's LLM is idle-unloaded. If a host shows sustained pressure, the first lever is its
  heavyweight LLM — confirm it idle-unloaded (or shorten the llama-swap TTL, `docs/runbooks/ai-model-swap.md`)
  — then, only if still pressured, downsize that node's Talos CP VM (`control_planes{}`, rolling reboot
  via `talosctl shutdown` — see `ai-host-setup.md`) rather than starving a dev-worker.

## Remote access (web terminals)

Each worker's ttyd terminal is a **passwordless-sudo shell** (it attaches c4's `main` tmux session).
Every path to it is authenticated. Until 2026-09-28 the direct LAN path answered anyone on
192.168.0.0/24 — a LAN shared with cloudlab and its CI runners — with no credentials, and nothing
checked the WebSocket's Origin (plans/2026-09-28-dw-web-terminal-auth-and-file-paste-plan.md).

| Path | URL | Authentication |
|---|---|---|
| Public (anywhere) | `https://dwN.chifor.me` (Homepage **Dev Workers** tile) | Cloudflare Access login; the worker then validates Access's JWT itself |
| LAN | `https://192.168.0.N/` (`https://dev-worker-N/`) | web login `c4` + the fleet LAN password, once per browser session |
| SSH | `ssh c4@192.168.0.N` | unchanged (keys) |

**How the gate works** (`ansible/roles/dev_worker/tasks/web_gate.yml`, `templates/Caddyfile.j2`).
One Caddy site answers all three names, inside a single `route` (written order):

1. **Origin guard** — a WebSocket upgrade must carry exactly one of the worker's own origins
   (`https://dwN.chifor.me`, `https://192.168.0.N`, `https://dev-worker-N`); missing or foreign → 403.
   Any other request carrying a foreign Origin → 403. This is what stops a page on another site
   (or a compromised sibling `*.chifor.me` app) from driving the shell with your session.
2. **Tunnel path** — a request carrying `Cf-Access-Jwt-Assertion` goes to `dw-access-verify`
   (127.0.0.1:7682, `forward_auth`): RS256 against the team keys
   (`https://chifor.cloudflareaccess.com/cdn-cgi/access/certs`), `aud` = this worker's Access app,
   exact issuer, `exp` required. Invalid → 403 (never a fallback to the LAN login); no signing keys
   → 503; validator down → 502. So a LAN host or a cluster pod cannot get in by inventing the header.
3. **LAN path** — no JWT header → Basic auth (`c4` + `dev_worker_web_lan_password`). The authenticated
   response sets `dw_lan` (`Secure; HttpOnly; SameSite=Strict`, 12 h in the browser), and a request
   presenting it skips the prompt. The cookie is not optional: **Safari/iOS do not send cached Basic
   credentials on the WebSocket handshake** (ttyd#1437), so without it the terminal would load and
   never connect on Apple devices.

The tunnel itself is unchanged: cloudflared still sends `Host: 192.168.0.N` with `noTLSVerify`
(`kubernetes/apps/apps/edge/cloudflared.yaml`), because the gate is chosen by the header a request
carries, not by the name it used. The dw Access apps set `same_site_cookie_attribute = "lax"`
(`kubernetes/infra/cloudflare/access.tf`; unset, Cloudflare sends the Access cookie with
`SameSite=None`).

**The LAN password.** One credential for the fleet, in `ansible/secrets/dev-worker.sops.yaml`:
`sops -d --extract '["dev_worker_web_lan_password"]' ansible/secrets/dev-worker.sops.yaml` — store it
in the password manager. The `dw_lan` cookie value is a bearer credential **equal to the password**
and does **not** expire server-side (the 12 h is only how long the browser keeps it). Rotate the
password, its bcrypt and the cookie secret **together** (`dev_worker_web_lan_password`,
`_password_bcrypt`, `_cookie_secret` — the `.example` file says how to mint each), then
`ansible-playbook dev-workers.yml -t web-gate`; every browser re-prompts once.

**Every converge proves the gate** from the worker itself: no credentials → 401, a forged JWT → 403
(even with a valid cookie), a cross-site WebSocket → 403 (even with a valid cookie), the LAN
password → 200 + cookie. The play fails otherwise. Gatus (`Dev workers` group) independently expects
**401** from each `https://192.168.0.N/` every 2 min and pages via `GatusEndpointDown` if a path
reopens — it proves the gate is shut, not that the terminal works.

**Rollout / rollback.** `ansible-playbook dev-workers.yml -l dev-worker-N -t web-gate` (the SOPS
pre_tasks carry the tag). A Caddy reload drops open web terminals; the browser reconnects to the same
tmux session. **Never roll back to the old Caddyfile** — it is an open root shell on the LAN. If the
gate misbehaves, contain instead: `sudo systemctl stop caddy` (web terminal off; SSH unaffected),
fix, re-run `-t web-gate`. If only the tunnel path fails, check `journalctl -u dw-access-verify` (a
recreated Access app changes its AUD: `tofu -chdir=kubernetes/infra/cloudflare output
dev_worker_access_aud` → `group_vars/dev_workers.yml`).

**Publishing a new worker** (`dwN.chifor.me`): ingress in `cloudflared.yaml` → `tofu -chdir=
kubernetes/infra/cloudflare apply` (creates Access **then** DNS — the DNS records `depends_on` the
Access apps) → add its AUD to `dev_worker_web_access_aud` → converge → `kubectl -n homepage rollout
restart deploy/homepage`. (The `dev_worker_enable_cloudflared` role toggle — per-VM cloudflared on
its own tunnel — is an ALTERNATIVE, not used here.)

**Threat model.** Public path: Cloudflare Access (`allow_email` + an 8 h session) and the worker's
own JWT check; enable 2FA on the Access login method and treat the Access session as
root-equivalent. LAN path: the fleet password (and the `dw_lan` cookie, which is equivalent).
Remaining gap: cloudflared → Caddy uses `noTLSVerify`, so an attacker able to intercept traffic on
the LAN could lift a JWT (a bearer token for its session) — follow-up: `originServerName` +
`caPool` with the workers' Caddy root CAs.

## Notes

- The role replaces the homelab 1,833-line `claude-worker-bootstrap.sh` with idempotent Ansible.
- Docker data-root is `/workspace/docker` (set via `daemon.json`) — not a `/var/lib/docker` bind.
- `tmp_hygiene` ships only simple tmpfiles.d aging; the homelab loopback `/tmp` cap + LRU evictor are
  intentionally not ported (gated by `dev_worker_tmp_hygiene_full`, a follow-up if ever needed).
- Scoped kubeconfig fan-out into `~/.kube/config` is operator/tofu work (out of scope for the role);
  the dashboard's k9s window degrades gracefully without one.
- **The `sessions` dashboard is deliberately excluded from tmux-resurrect snapshots.** It is code
  (`claude-dashboard`) rebuilt at every boot, whereas resurrect's restore renames windows **by index**
  and does not check that the window at that index is the one it saved. Since the launcher builds the
  dashboard exactly as the tmux server starts — which is when continuum fires its restore — both write
  the same session, and a snapshot whose window list has drifted wins. `@resurrect-hook-post-save-layout`
  (`/usr/local/bin/tmux-resurrect-filter`) strips the dashboard from each snapshot before resurrect
  repoints `last` at it. **`main` and ad-hoc sessions are still saved and restored** — this is not a
  persistence opt-out. Renaming `$SESSION` in `claude-dashboard.sh` without renaming
  `DASHBOARD_SESSION` in the filter silently re-arms the bug; `just test-dev-worker` pins them together.
  - How it presented (dev-worker-4, 2026-08-02 → 2026-08-16): `home` is the one window left as a plain
    shell, so exiting it closed it for good; `renumber-windows on` slid the rest into indices 1–6 and
    the next snapshot recorded those six. At the following boot the launcher rebuilt all seven windows
    correctly and the restore then relabelled 1–6 from that stale snapshot, sliding every name one
    window left (the `home` shell became "system", htop became "jobs", …) while index 7 kept its own
    name, so `cheats` appeared twice. The mislabelled result was saved again 15 minutes later, which is
    what made it survive three reboots. Nothing goes red in this state — the unit is `active`, no log
    line is written, and there are still seven windows — so `tmux list-windows` is the only check.
  - Repairing a worker already in that state: the windows are in the right order and only the *names*
    are wrong, so rename in place (`tmux rename-window -t sessions:<i> <name>`) rather than killing the
    session — window 1 is `home` and usually has a live `claude` in it. Also kill any pane whose
    `pane_start_command` mentions `resurrect/restore/pane_contents` (restore debris), and run the
    filter once over `$(readlink -f ~/.local/share/tmux/resurrect/last)` so a reboot before the next
    save cannot restore the corruption.
