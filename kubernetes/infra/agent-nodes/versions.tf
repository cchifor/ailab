terraform {
  required_version = ">= 1.6.0"
  required_providers {
    # Every stack that uses bpg/proxmox carries the same pin, or is one grouped PR behind: infra/
    # (Talos CPs), runners, dev-workers, registry-lxc, reviewers, agent-nodes and the root tofu/
    # module. renovate.json's proxmox rule moves them as one group, in a PR a person merges, and that
    # PR edits only the stacks still behind. The five without lockfiles reached ~> 0.127 on
    # 2026-12-19 (75dc361d), before the group existed, so the 0.127 group PR moves only agent-nodes
    # and reviewers, with their lockfiles.
    proxmox = {
      source  = "bpg/proxmox"
      version = "~> 0.127"
    }
    # Worker JOIN reuses the EXISTING cluster PKI: the talos provider here only renders the worker
    # machine-config + applies it. The machine_secrets themselves come from infra/ remote state
    # (talos-agent join reuses talos_machine_secrets.this) — see talos.tf. Pin == infra/versions.tf.
    talos = {
      source  = "siderolabs/talos"
      version = "~> 0.12"
    }
    # node-labels.tf (the pool label + taint, applied cluster-side). The live state was written by
    # 3.2.1.
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 3.2"
    }
  }
}
