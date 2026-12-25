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
  }
}
