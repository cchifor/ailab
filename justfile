# ailab task runner — run from WSL2 Ubuntu (Ansible needs a Linux control node).
# `just` docs: https://github.com/casey/just  |  run `just` to list recipes.

set shell := ["bash", "-uc"]
# Arguments also reach a recipe's shell as "$@", each one whole. Only `registry` reads them that way; {{args}} pastes them
# into the command line, where the shell splits and expands them again. The setting, and not the [positional-arguments]
# attribute: a just older than 1.29 (Ubuntu 24.04 has 1.21) refuses the whole file over an unknown attribute.
set positional-arguments

ansible_dir := "ansible"
tofu_dir    := "tofu"

# Default: list recipes
default:
    @just --list

# Install Ansible + OpenTofu + collections into WSL (idempotent)
bootstrap:
    bash scripts/bootstrap-wsl.sh

# Read-only inventory of nodes + QNAP -> docs/_generated/
discover:
    bash scripts/discover.sh

# Ansible: full host config (base + thunderbolt + storage net + mounts)
net:
    cd {{ansible_dir}} && ansible-playbook site.yml

# Ansible: only the Thunderbolt/USB4 + storage-network bring-up
links:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags net

# Ansible: validate links (iperf3 / ethtool / boltctl) -> docs/_generated/
validate:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags validate

# Ansible: host node_exporter on the Proxmox hosts (feeds the AI Lab Fleet Grafana dashboard)
node-exporter:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags monitoring

# Ansible: pin the CPU scaling governor to performance on the Proxmox hosts
perf:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags performance

# Ansible: converge the LVM thin pool's zeroing (pve_thin_pool_zero; OFF on node1/2 only) and discards mode
# (pve_thin_pool_discards; nopassdown on all three) on the Proxmox hosts. A change reloads the pool online (a brief
# guest I/O pause): ONE host at a time, e.g. `just thinpool --limit ai-node2` (docs/runbooks/node-maintenance.md
# "Thin-pool zeroing" and "Thin-pool discards").
thinpool *args:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags thinpool {{args}}

# Ansible: EC fan driver (ec_su_axb35, DKMS) + CPU-fan curve + ec-fan-governor + fan metrics on the Proxmox
# hosts (pve_ec_fan_enabled: all three ai-nodes). `just ec-fan --limit ai-node1 --check --diff` first
# (docs/runbooks/node-maintenance.md "EC fan curve").
ec-fan *args:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags ec_fan {{args}}

# Ansible: the nightly, chunked, IO-pressure-guarded trim of every running container's local-lvm volumes on
# the Proxmox hosts (pve_lxc_fstrim_enabled per host). ONE host at a time, check mode first:
# `just lxc-fstrim --limit ai-node2 --check --diff` (docs/runbooks/node-maintenance.md "LXC volume trim").
lxc-fstrim *args:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags lxc_fstrim {{args}}

# Ansible: boot-order guard. pve-guests waits, bounded, for the NFS storage that holds an onboot VM's disk (the
# Talos CPs on qnap-nfs, ADR 0043). It takes effect at the next boot. ONE host at a time, `--check --diff` first:
# `just nfs-disk-gate --limit ai-node1 --check --diff` (docs/runbooks/node-maintenance.md "Boot-order guard").
nfs-disk-gate *args:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags nfs_disk_gate {{args}}

# Ansible: the Thunderbolt storage-link TX wedge detector, ALERT ONLY (pve_storage_link_watch_enabled: the
# storage_role tb hosts, ai-node1/2; it never touches the link). `--check --diff` first:
# `just storage-link-watch --limit ai-node1 --check --diff` (docs/runbooks/qnap-storage-setup.md "13. Thunderbolt TX wedge").
storage-link-watch *args:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags storage_link_watch {{args}}

# THERE IS NO APPLY RECIPE for the relay-agent host roles (relay_agent_vm_deadline_stop, relay_agent_vnet_dns,
# relay_agent_outer_filter, relay_agent_sdn_guard, relay_agent_vm_build_seed): each Proxmox host converges
# itself from a signed release tag (ansible/relay-agent-host.yml, run on the host by its own pull timer), and
# the Proxmox API objects are applied in the cluster from merged main (docs/runbooks/relay-agent-automation.md).
# What is left for a person to run is this one recipe. It reads files: no network, no credential, no plan.
# Every validator's `check`, every relay-agent unit test, `bash -n` and the behaviour tests of the shell files,
# a YAML parse, and `tofu fmt -check` when tofu is installed.
# READ-ONLY: every offline check of the Relay agent VM automation (relay VM provider, relay#1051).
relay-agent-offline-check:
    bash scripts/relay-agent-offline-check.sh

# DRAFT, READ-ONLY: the offline checks of the SDN module for the agent VNets (relay VM provider plan S20b).
# Reads files; no credential, no API, no `tofu init`, no plan. `tofu validate` against the locked provider is
# CI's (.gitea/workflows/relay-agent-sdn.yaml) and the operator's (docs/runbooks/relay-agent-sdn.md).
relay-agent-sdn-check:
    python scripts/edge/agent_pins.py check
    python scripts/relay_agent_sdn.py check
    python -m unittest scripts.tests.test_relay_agent_sdn
    bash scripts/tests/test-relay-agent-sdn-deadman.sh
    tofu -chdir=kubernetes/infra/relay-agent-sdn fmt -check -diff

# DRAFT, READ-ONLY: the offline checks of the firewall-as-code module (relay VM provider plan S21b). Reads
# files; no credential, no API, no `tofu init`, no plan (docs/runbooks/relay-agent-vm-firewall.md).
relay-agent-firewall-check:
    python scripts/edge/agent_pins.py check
    python scripts/relay_agent_firewall.py check
    python -m unittest scripts.tests.test_relay_agent_firewall
    tofu -chdir=kubernetes/infra/relay-agent-firewall fmt -check -diff

# Ansible: start onboot guests whose NFS storage was late at boot (power-cut race with the QNAP). It takes effect at
# the next boot. ONE host at a time, `--check --diff` first: `just autostart --limit ai-node1 --check --diff`.
autostart *args:
    cd {{ansible_dir}} && ansible-playbook site.yml --tags autostart {{args}}

# Ansible: connectivity check
ping:
    cd {{ansible_dir}} && ansible pve_nodes -m ping

# Ansible: provision/refresh the self-hosted GitHub Actions runner VMs (cchifor/platform pool).
# Create the VMs first (OpenTofu, one runner per apply from its saved plan: docs/runbooks/ci-runners.md §3)
# + the github-runner SOPS secret.
# Dedicated playbook (not site.yml), so a full `just net` never touches the runner VMs.
# See docs/runbooks/ci-runners.md.
# Extra args pass through (`just runners --tags github_runner_retire --check --diff`, `-l ci-runner-1`).
runners *args:
    cd {{ansible_dir}} && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
      ansible-playbook runners.yml {{args}}

# Ansible: connectivity check for the runner VMs
ping-runners:
    cd {{ansible_dir}} && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" ansible github_runners -m ping

# Ansible: install/register the Gitea Actions runner (act_runner, host mode) on the node1/node2 runner
# VMs, ALONGSIDE the GitHub agent (forge-migration pilot). Run `just runners` first (base toolchain +
# `runner` user) and create the gitea-runner SOPS secret (org runner token). See docs/runbooks/ci-runners.md.
gitea-runners:
    cd {{ansible_dir}} && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
      ansible-playbook gitea-runners.yml

# Ansible: the light runner pool's VM only (docs/runbooks/ci-runners.md, "Light pool"). The same playbook, limited to
# gitea_light_runners: the heavy play skips these hosts (gitea_runner_enabled: false), the light play converges them.
# This recipe is the one that may CONVERT a heavy VM (gitea_light_runner_convert): drain it in Gitea first. The role
# refuses while the heavy act_runner has a job, and a plain `just gitea-runners` leaves an unconverted VM alone.
# Extra args pass through (`just gitea-light-runners -e gitea_light_slots=1` for one slot first).
gitea-light-runners *args:
    cd {{ansible_dir}} && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
      ansible-playbook gitea-runners.yml --limit gitea_light_runners -e gitea_light_runner_convert=true {{args}}

# Ansible: connectivity check for the Gitea Actions runner VMs
ping-gitea-runners:
    cd {{ansible_dir}} && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" ansible gitea_runners -m ping

# Ansible: configure + register the cloud-ci pool, the opportunistic Gitea runners cloud-ci-N on the
# CLOUDLAB cluster (ADR 0032): base toolchain (no GitHub agent) + act_runner. The VMs themselves are
# created by cloudlab's tofu first (../cloudlab `just ci-runners-plan <name>`, then `just ci-runners-apply <name>`,
# which applies only that saved plan: one runner per apply. C1 moves a runner to the Lab VLAN only once its name is in
# cloudlab's lab_vlan_guests, by its own PR: docs/runbooks/dev-workers.md, "VLAN move (C1)"). The pool's one name is
# `cloud-ci` (docs/runbooks/ci-runners.md, "Naming"); `cloud-runners` is the old name of this recipe and
# stays as an alias. Extra args pass through (`just cloud-ci --check --diff`, `-l cloud-ci-1`, `--syntax-check`).
cloud-ci *args:
    cd {{ansible_dir}} && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey       ansible-playbook cloud-runners.yml {{args}}
alias cloud-runners := cloud-ci

# Ansible: connectivity check for the cloud-ci pool (powered off when cloud-power's Auto OFF is enabled)
ping-cloud-ci:
    cd {{ansible_dir}} && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" ansible cloud_gitea_runners -m ping
alias ping-cloud-runners := ping-cloud-ci

# A saved plan is applied only while it is current: the plan recipe writes <name>.tfplan.meta beside <name>.tfplan
# (the commit, the working tree and the time the plan run starts), and the apply recipe refuses the plan unless the
# commit and the working tree are the same now and the plan is younger than this many minutes.
tfplan_max_age_min := "30"
# The working tree as the meta records it: tracked changes by content, untracked files by name.
tfplan_tree := "{ git status --porcelain=v1 --untracked-files=all -z; git diff --no-ext-diff --no-textconv --no-color --binary HEAD; } | sha256sum | cut -d' ' -f1"

# The guard refuses when this checkout has no current state: since 2026-12-27 it lives on dev-worker-4
# (docs/runbooks/dev-workers.md, "State and known plan lines").
# ONE VM per apply, from a saved plan: the known plan lines, and C1 (a worker moves to the Lab VLAN once its name is in
# lab_vlan_guests, kubernetes/infra/dev-workers/lab-vlan.tf; its move is that PR, then these two recipes for it;
# docs/runbooks/dev-workers.md, "VLAN move (C1)").
# `dev-workers-plan <name>` plans proxmox_virtual_environment_vm.dev_worker["<name>"], saves the plan as
# kubernetes/infra/dev-workers/<name>.tfplan with <name>.tfplan.meta beside it (both gitignored) and shows it;
# `dev-workers-apply <name>` applies that saved file and nothing else, and removes both once the apply has started,
# whether it succeeds, fails or is interrupted. It refuses without them, and refuses a stale plan: one planned at
# another commit, from a working tree that has changed since, or more than tfplan_max_age_min minutes ago. Then plan
# again and read it. With no name the plan is the whole module and saves nothing; there is no whole-module apply recipe.
# OpenTofu: plan/apply ONLY the dev-worker VMs (separate state from runners + Talos).
dev-workers-plan name="":
    #!/usr/bin/env bash
    set -euo pipefail
    bash scripts/require-tofu-state.sh kubernetes/infra/dev-workers
    name={{quote(name)}}
    if [ -z "$name" ]; then
      exec tofu -chdir=kubernetes/infra/dev-workers plan
    fi
    [[ "$name" =~ ^dev-(worker-[0-9]+|operator)$ ]] || { echo "dev-workers-plan: '$name' is not a dev_worker_nodes name (dev-worker-N, dev-operator)" >&2; exit 2; }
    plan="kubernetes/infra/dev-workers/$name.tfplan"
    # An older saved plan never outlives a new plan run, even a failed one.
    rm -f -- "$plan" "$plan.meta"
    # What dev-workers-apply checks the plan against, read before the plan starts.
    commit=$(git rev-parse HEAD)
    status=$(git status --porcelain=v1 --untracked-files=all)
    [ -z "$status" ] && clean=yes || clean=no
    tree=$({{tfplan_tree}})
    planned_at=$(date +%s)
    tofu -chdir=kubernetes/infra/dev-workers plan -target="proxmox_virtual_environment_vm.dev_worker[\"$name\"]" -out="$name.tfplan"
    plan_sha256=$(sha256sum < "$plan" | cut -d' ' -f1)
    printf 'commit=%s\nclean=%s\ntree=%s\nplanned_at=%s\nplan_sha256=%s\n' "$commit" "$clean" "$tree" "$planned_at" "$plan_sha256" > "$plan.meta"
    exec tofu -chdir=kubernetes/infra/dev-workers show "$name.tfplan"
# OpenTofu: apply ONE dev-worker VM's saved plan (`just dev-workers-plan <name>` first, and read it).
dev-workers-apply name:
    #!/usr/bin/env bash
    set -euo pipefail
    bash scripts/require-tofu-state.sh kubernetes/infra/dev-workers
    name={{quote(name)}}
    [[ "$name" =~ ^dev-(worker-[0-9]+|operator)$ ]] || { echo "dev-workers-apply: '$name' is not a dev_worker_nodes name (dev-worker-N, dev-operator); there is no whole-module apply" >&2; exit 2; }
    plan="kubernetes/infra/dev-workers/$name.tfplan"
    [ -f "$plan" ] || { echo "dev-workers-apply: no saved plan $plan: run 'just dev-workers-plan $name' and read it first" >&2; exit 2; }
    stale() { echo "dev-workers-apply: refusing the saved plan $plan: $1. Run 'just dev-workers-plan $name' again, read it, then apply it." >&2; exit 2; }
    [ -f "$plan.meta" ] || stale "it has no $plan.meta, which 'just dev-workers-plan $name' writes with it"
    meta() { sed -n "s/^$1=//p" "$plan.meta"; }
    [ "$(meta plan_sha256)" = "$(sha256sum < "$plan" | cut -d' ' -f1)" ] || stale "$plan.meta was written for another plan"
    head=$(git rev-parse HEAD)
    [ "$(meta commit)" = "$head" ] || stale "it was planned at commit $(meta commit), and the checkout is at $head now"
    tree=$({{tfplan_tree}})
    [ "$(meta tree)" = "$tree" ] || stale "the working tree has changed since it was planned (it was $([ "$(meta clean)" = yes ] && echo clean || echo 'not clean') then)"
    planned_at=$(meta planned_at)
    [[ "$planned_at" =~ ^[0-9]+$ ]] || stale "$plan.meta has no plan time"
    age=$(( $(date +%s) - planned_at ))
    [ "$age" -ge 0 ] || stale "its plan time is in the future"
    [ "$age" -lt $(( {{tfplan_max_age_min}} * 60 )) ] || stale "it is $(( age / 60 )) minutes old, and the limit is {{tfplan_max_age_min}}"
    # From here the saved plan is spent, however the apply ends: applied, failed or interrupted, the plan and its meta
    # are removed, so a retry is a new plan, read first (docs/runbooks/dev-workers.md, VLAN move step 7).
    trap 'rm -f -- "$plan" "$plan.meta"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    tofu -chdir=kubernetes/infra/dev-workers apply "$name.tfplan"

# Ansible: provision/refresh the interactive dev-worker VMs (Claude Code + Codex).
# Create the VMs first (just dev-workers-plan <name>, then just dev-workers-apply <name>). Dedicated playbook (not site.yml).
# See docs/runbooks/dev-workers.md.
dev-workers:
    cd {{ansible_dir}} && SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
      ansible-playbook dev-workers.yml

# Ansible: connectivity check for the dev-worker VMs
ping-dev-workers:
    cd {{ansible_dir}} && ansible dev_workers -m ping

# The operator VM's own playbook, never part of `just dev-workers`: it is not a dev-worker slot and gets
# none of the fleet features. Preview first: just dev-operator --check --diff
# (docs/runbooks/dev-workers.md, "The operator VM").
# Ansible: provision/refresh the operator VM (dev-operator; inventory group operators)
dev-operator *args:
    cd {{ansible_dir}} && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
      ansible-playbook dev-operator.yml {{args}}

# Ansible: the relay-bus agent skill (Relay v0.9.0+) for the dev-workers' agent user. Opt-in per host
# (relay_agent_skill_enabled) and never part of `just dev-workers`. Needs the release's two skill assets
# on the controller; one host at a time, check first:
#   just relay-agent-skill --limit dev-worker-1 -e relay_agent_skill_source_dir=<dir> --check --diff
# See docs/runbooks/relay-connectors.md § "The relay-bus skill".
relay-agent-skill *args:
    cd {{ansible_dir}} && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" ansible-playbook relay-agent-skill.yml {{args}}

# OpenTofu: plan/apply ONLY the Talos AGENT node pool (AgentForge v2 compute; separate state from
# runners/dev-workers/Talos-CPs). Talos WORKERS that JOIN the existing cluster — the module reads
# infra/'s state READ-ONLY for the cluster machine_secrets (Option B, ADR 0019), so `tofu apply` in
# infra/ must have run once to expose the machine_secrets/client_configuration outputs FIRST. Run
# from Windows in practice (the talos provider is windows_amd64) — these are the WSL mirrors.
# Requires the Talos nocloud image staged on each node (scripts/stage-talos-image.sh) FIRST.
# relay-worker-1 (relay-workers.tf) is declared in the gitignored relay-workers.auto.tfvars beside
# terraform.tfvars, which OpenTofu loads on EVERY plan/apply here and from a direct Windows tofu.exe.
# Without it a plan would destroy that node, which prevent_destroy refuses (fail closed).
agent-nodes-plan:
    tofu -chdir=kubernetes/infra/agent-nodes plan
# Depends on nested-virt-verify (Stage-2 gate): never provision the Kata pool against a host lacking nested=Y.
agent-nodes-apply: nested-virt-verify
    tofu -chdir=kubernetes/infra/agent-nodes apply

# OpenTofu: plan/apply ONLY the Zot registry LXC (separate state from runners/dev-workers/Talos).
registry-plan:
    tofu -chdir=kubernetes/infra/registry-lxc plan
registry-apply:
    tofu -chdir=kubernetes/infra/registry-lxc apply

# Ansible: provision/refresh the Zot registry (registry.chifor.me). Create the LXC first
# (just registry-apply) + the registry SOPS secret. Dedicated playbook (not site.yml).
# See kubernetes/infra/registry/README.md.
# Extra args pass through: `just registry -e registry_zot_config_allow_restart=true` (docs/runbooks/registry-cache.md,
# "Reload or restart"). ansible-playbook gets each one exactly as your shell gave it to just. It then splits the value of
# `-e key=value` at spaces itself: give a value with spaces as JSON, -e '{"key": "a b"}'.
registry *ARGS:
    cd {{ansible_dir}} && SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
      ansible-playbook registry.yml "$@"

# Ansible: connectivity check for the registry LXC
ping-registry:
    cd {{ansible_dir}} && ansible registry -m ping

# Mirror an upstream image into the Zot registry (registry.chifor.me), preserving the multi-arch index + digest.
# Uses `docker buildx imagetools create` (no skopeo needed); authenticates as `ci` from the registry SOPS secret.
# Run from the main checkout (needs the gitignored age key). The Zot catch-all retention keeps tagged images.
# e.g.: just mirror-image ghcr.io/headlamp-k8s/headlamp-plugin-flux:v0.6.0 registry.chifor.me/headlamp-k8s/headlamp-plugin-flux:v0.6.0
mirror-image src dst:
    #!/usr/bin/env bash
    set -euo pipefail
    cd '{{justfile_directory()}}'   # so the relative SOPS/age-key paths resolve regardless of invocation CWD
    SOPS_AGE_KEY_FILE=kubernetes/infra/_out/age.agekey \
      sops -d --extract '["registry_ci_password"]' ansible/secrets/registry.sops.yaml \
      | docker login registry.chifor.me -u ci --password-stdin
    # `imagetools create` PUSHES to the --tag registry by default (no --push flag exists; --dry-run skips).
    docker buildx imagetools create --tag '{{dst}}' '{{src}}'
    echo "--- mirrored; pin THIS index digest in the manifest: ---"
    docker buildx imagetools inspect '{{dst}}'

# Test the gitea-runner cleanup + workspace-reclaim logic (mocked docker/df/systemctl; no VM needed)
test-gitea-runner:
    bash {{ansible_dir}}/roles/gitea_runner/tests/test-cleanup.sh
    bash {{ansible_dir}}/roles/gitea_runner/tests/test-reclaim.sh
    bash {{ansible_dir}}/roles/gitea_runner/tests/test-fstrim-chunked.sh
    python3 {{ansible_dir}}/roles/gitea_runner/tests/test-reap.py
    python3 {{ansible_dir}}/roles/gitea_runner/tests/test-cache-verify.py

# Test the dev-worker tmux persistence wiring (drives a private tmux server; no VM needed).
# On Windows/Git Bash there is no tmux, so section [A] reports NOT RUN — CI sets REQUIRE_TMUX=1.
test-dev-worker:
    bash {{ansible_dir}}/roles/dev_worker/tests/test-tmux-persistence.sh

# Test the QNAP versitygw supervisor's decision logic (stubbed curl/start.sh; no NAS needed).
# The negative cases are the point: a sick disk must NOT trigger a restart, and a stuck probe must
# NOT allow a second one to start — the two things the old watchdog got wrong on 2026-09-08.
# Needs a real Linux /proc and two distinct filesystems (/tmp + /dev/shm), so run it under WSL.
test-versitygw-watchdog:
    bash scripts/tests/test-qnap-versitygw-watchdog.sh

# Lint
lint:
    cd {{ansible_dir}} && ansible-lint || true
    cd {{tofu_dir}} && tofu fmt -check -recursive && tofu validate

# OpenTofu
init:
    cd {{tofu_dir}} && tofu init
plan:
    cd {{tofu_dir}} && tofu plan
apply:
    cd {{tofu_dir}} && tofu apply
fmt:
    cd {{tofu_dir}} && tofu fmt -recursive

# Show everything Proxmox knows about storage (needs API token in tfvars/env)
storage-status:
    cd {{ansible_dir}} && ansible pve_nodes -b -m command -a "pvesm status" --one-line

# ============================ Cluster tooling (ex-AgentForge activation) ============================
# What survived the AgentForge retirement (2026-10-31, ADR 0041): the nested-virt gate for the agent-node
# Kata pool, the static manifest checks, the image pinning helper and the OpenBao bootstrap status. The
# OpenBao bootstrap Jobs are described in docs/runbooks/openbao-recovery.md.

# Stage-2 gate: assert AMD nested virt is live on every Proxmox host (Kata /dev/kvm prereq)
nested-virt-verify:
    python scripts/check-nested-virt.py

# Verify hand-computed content hashes (the LiteLLM checksum/config and checksum/chatgpt-chat
# annotations) haven't silently drifted from the content they describe. Static-only.
af-verify-hashes:
    python scripts/check-inline-hashes.py

# Fail-closed `kustomize build` + `kubeconform -strict` over every Flux Kustomization path this
# checkout can build (kubernetes/apps/clusters/ai, excluding the two Kustomizations sourced from a
# different repo — see scripts/manifest-paths.py). Needs docker. This is what
# .gitea/workflows/manifests.yaml runs on every PR and every push to main.
manifest-lint:
    bash scripts/manifest-lint.sh

# Needs the pinned Relay checkout (`npm ci` done), Node 22.21+ and helm on PATH, and the five pinned
# release assets (docs/runbooks/relay-researcher-installation.md, I5). CI cannot run it: the Relay
# repository and its release assets are private. After an agent-only update (the inputs pin an
# `agentRelease`, runbook "Agent-only update") also pass the agent release's asset directory:
# `just relay-researcher-reproduce <relay> <assets> HEAD <agent-assets>`; without one it is refused.
# Re-run the Relay researcher I4 generator and I5 import against `ref`; fail on any byte difference
relay-researcher-reproduce relay assets ref="HEAD" agent_assets="":
    python3 scripts/relay-researcher-reproduce.py --relay {{relay}} --assets {{assets}} --ref {{ref}}{{ if agent_assets == "" { "" } else { " --agent-assets " + agent_assets } }}

# Verify the two LiteLLM consumer spans (Open WebUI's Local-group model_ids, litellm.yaml's
# checksum/config annotation) still agree with litellm.yaml's model_list that derives them. dsh is
# not one: it takes its models from llm-router (ADR 0039). Static-only; this is what
# .gitea/workflows/manifests.yaml runs.
af-verify-litellm:
    python scripts/gen-litellm-consumers.py --check

# Regenerate those two spans from model_list after adding/removing/hiding a route.
af-gen-litellm:
    python scripts/gen-litellm-consumers.py --write

# PREFLIGHT #2: assert the host-mode Gitea act_runner CI pool is fit before the Stage-0/Stage-4 image
# builds run on it (daemon, docker, host-mode label, egress, capacity + the Gitea-API online check).
# Needs GITEA_TOKEN (scope read:admin,read:organization); use `--skip-api` for host-side only. See
# docs/runbooks/ci-runners.md §8.
ci-runners-preflight *args:
    python scripts/check-ci-runners.py {{args}}

# Pin the bootstrap-class image: the orchestrator that OpenBao's init/unseal/provision Jobs run (the CP's
# agentforge-platform image left with AgentForge, ADR 0041). Its own commit. Usage:
#   just pin-bootstrap sha256:<orch>
pin-bootstrap orchestrator:
    python scripts/pin-image-digests.py "orchestrator={{orchestrator}}"

# Stage-4 pin: workload image digests. Usage: just pin-workloads broker=sha256:.. sandbox=sha256:.. ...
pin-workloads +pins:
    python scripts/pin-image-digests.py {{pins}}

# Stage-1 verify: OpenBao init/unseal/provision + the canary SecretStore login (the E2E k8s-auth proof)
openbao-status:
    kubectl --context admin@ai -n openbao get pods,jobs,secrets,cm,secretstore,externalsecret 2>/dev/null || true
    @echo "--- canary ExternalSecret (must be Ready=True after provision) ---"
    kubectl --context admin@ai -n openbao get externalsecret openbao-canary -o jsonpath='{range .status.conditions[*]}{.type}={.status} {end}{"\n"}' 2>/dev/null || true

# NB: `agent-nodes-plan`/`agent-nodes-apply` already exist above; run `just nested-virt-verify` FIRST
# (Stage-2 gate) before `just agent-nodes-apply` — the Kata pool needs nested=Y on the target hosts.

# ---- Edge ingress (ADR 0040, docs/standards/edge-ingress.md, docs/runbooks/edge-ingress.md) ----
# Render the edge proxy's Caddyfile from kubernetes/edge/hostnames.yaml (commit both; CI fails on drift).
edge-render:
    python scripts/edge/render.py

# The Cloudflare module's edge records (ADR 0040 P4). render.py --check first: the generated
# kubernetes/edge/dns-records.json must be exactly the renderer's output for the committed registry
# (the plan's own hashes are self-reported). Inputs: docs/runbooks/edge-ingress.md, "Applying".
edge-dns-plan *args:
    python scripts/edge/render.py --check
    tofu -chdir=kubernetes/infra/cloudflare plan {{args}}
edge-dns-apply *args:
    python scripts/edge/render.py --check
    tofu -chdir=kubernetes/infra/cloudflare apply {{args}}
# The record guards refuse a forged dns-records.json (hashes recomputed, a published key renamed): `tofu test` with a
# mocked provider on a copy of the module, in docker. No credentials; needs network for `tofu init`.
edge-dns-guards-test:
    python scripts/tests/cloudflare_dns_guards.py

# Every in-cluster caller of a cluster_access host (router, relay) can reach the edge proxy (live cluster, read-only).
# Exit 1 lists a BLOCKED caller: give it a grant in kubernetes/apps/apps/edge/proxy/cluster-egress.yaml.
edge-callers-audit *args:
    python scripts/edge/audit-cluster-callers.py {{args}}

# Smoke every registry host through the VIP (the registry's `vip`) with SNI/Host set, from a LAN host.
# `just edge-smoke --as untrusted` from a pod or other non-trusted source expects 403 for every
# host that is not direct.
edge-smoke *args:
    python scripts/edge/smoke.py {{args}}

# The renderer's and the reconciler's unit tests, and the docker runtime fixture (the pinned Caddy).
edge-test:
    python -m unittest scripts.tests.test_edge_render scripts.tests.test_edge_gateway scripts.tests.test_estate_provision_matrix scripts.tests.test_edge_audit_callers scripts.tests.test_agent_pins
    python scripts/tests/edge_runtime.py

# The home gateway (UniFi) half: kubernetes/edge/gateway.yaml + the lan_dns hosts. `plan` prints the
# diff and a plan hash and never mutates; `apply` carries out exactly the plan whose hash it is given.
# Commit kubernetes/edge/gateway-state.yaml after every apply. Options: --only dhcp|dns|forward,
# --adopt KEY, --forget KEY (the same ones on plan and apply: they are part of the hash).
edge-gateway-plan *args:
    python scripts/edge/gateway.py plan {{args}}

edge-gateway-apply *args:
    python scripts/edge/gateway.py apply {{args}}

# Hosted SpecPulse offline backup and restore drill (phase 2.5; docs/runbooks/specpulse-hosted.md "Offline backup and
# restore drill"). The host runs only docker, git and this script; every tool runs in the pinned tooling image. READ-ONLY on
# the cluster except the one-off copy pod (sp-backup) and the drill namespace (sp-restore-drill). Never scales, commits,
# merges or touches Flux: the stop and resume steps are reviewed Git commits. The recipes fail closed without
# kubernetes/apps/specpulse-hosted/backup/recipients.txt (the owner generates the key: `just sp-backup-keygen`).
sp-backup-build:
    bash scripts/specpulse-backup.sh build

# Generates the age keypair in a network-disabled container; the private identity goes ONLY to the clipboard (paste it
# into the password manager, then Enter), the public recipient is printed.
sp-backup-keygen:
    bash scripts/specpulse-backup.sh keygen

# BEFORE the outage: proves the identity in the password manager (on the clipboard) decrypts what the committed recipients
# file encrypts (a random fixture, nothing real). Run it before the first stop commit.
sp-backup-keycheck:
    bash scripts/specpulse-backup.sh keycheck

# BEFORE the first stop commit (see also `sp-backup-baseline-supersede`): records image IDs, revisions and the installer Job resolved from the applied revision.
sp-backup-baseline:
    bash scripts/specpulse-backup.sh baseline

# The same, finalizing an open cycle first (refuses while a capture or a drill is active).
sp-backup-baseline-supersede:
    bash scripts/specpulse-backup.sh baseline --supersede

# After a capture was KILLED (power cut, closed terminal): clears its stranded `sets/.lock` and `run/copy.json` once the copy pod
# and the deny policy are gone from the cluster (the stranded-pod procedure in the runbook), then `sp-backup-finalize` works.
sp-backup-recover-capture:
    bash scripts/specpulse-backup.sh recover-capture

# Ends a backup cycle (after the resume, and after the drill-down if a drill ran) so the next `sp-backup-baseline` can start.
# Refuses while a capture or a drill is active; archives the cycle's records, never deletes the drill's ownership record.
sp-backup-finalize:
    bash scripts/specpulse-backup.sh finalize

# AFTER both stop commits (BASE = the applied revision at the baseline, FIRST = app stop, SECOND = identity stop): only
# those two replica counts may differ, in that order; the stopped revisions are DERIVED from them, never observed.
sp-backup-stopped base_sha first_sha second_sha:
    bash scripts/specpulse-backup.sh stopped {{quote(base_sha)}} {{quote(first_sha)}} {{quote(second_sha)}}

# Starts the 90 min outage budget at the FIRST stop; refuses to restart a running clock.
sp-backup-clock-start:
    bash scripts/specpulse-backup.sh clock-start

# Read-only two-sample quiesce preconditions.
sp-backup-check:
    bash scripts/specpulse-backup.sh check

# Capture the matched, encrypted set (public key only; never decrypts). RECIPIENT is the independently confirmed public key.
sp-backup recipient:
    bash scripts/specpulse-backup.sh backup {{quote(recipient)}}

# Ciphertext to the dedicated bucket (bucket-scoped uploader key on the clipboard: access key id, newline, secret), then start
# the unscheduled off-site leg as printed. Drive read-back with an independent rclone config follows.
sp-backup-upload stamp:
    bash scripts/specpulse-backup.sh upload {{quote(stamp)}}

sp-backup-readback stamp manifest_sha256:
    bash scripts/specpulse-backup.sh readback {{quote(stamp)}} {{quote(manifest_sha256)}}

# One-off, with the owner present: the read-back's own READ-ONLY Drive authorization (one browser sign-in on the printed
# http://127.0.0.1:53682/ link) plus the escrowed crypt values (SP_CRYPT_ESCROW), into ~/.sp-readback/rclone.conf, verified.
sp-readback-auth:
    bash scripts/specpulse-readback-auth.sh

# Re-checks that config (it lists the decrypted backups; the scope is exactly drive.readonly). Every few months keeps it alive.
sp-readback-auth-verify:
    bash scripts/specpulse-readback-auth.sh verify

# Restore drill into the isolated namespace. MANIFEST_SHA256 is the digest the owner recorded for this STAMP. Needs the key
# on the clipboard and SP_SOPS_AGE_KEY (path of the estate age identity, read-only, network-disabled container). SP_SPOOL_MIB
# (optional) overrides the decryptor spool size, which is otherwise derived from the largest artifact.
sp-restore-drill stamp manifest_sha256:
    bash scripts/specpulse-backup.sh drill {{quote(stamp)}} {{quote(manifest_sha256)}}

# Removes the drill namespace and reports (never deletes) any PV it left.
sp-restore-drill-down:
    bash scripts/specpulse-backup.sh drill-down

# Local Docker rehearsal with fault injection (no cluster, no key, no Drive).
sp-backup-rehearsal:
    bash scripts/tests/specpulse-backup-rehearsal.sh
