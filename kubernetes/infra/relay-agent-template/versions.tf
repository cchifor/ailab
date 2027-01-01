terraform {
  required_version = ">= 1.6.0"
  required_providers {
    proxmox = {
      source = "bpg/proxmox"
      # ONE constraint for the agent VM modules: the same as ../relay-agent-sdn, ../relay-agent-firewall and
      # ../relay-agent-pool (scripts/tests/test_relay_agent_tofu_modules.py holds them in step).
      #
      # The resource, data source and attribute names in main.tf were read in the provider's documentation at
      # the tag v0.127.0, and `tofu validate` took them on a workstation with that version on 2026-12-26. `tofu validate`
      # in CI (.gitea/workflows/relay-agent-sdn.yaml) is what proves the names, against the version that
      # .terraform.lock.hcl pins. The lock file is produced by CI (.gitea/workflows/relay-agent-site-render.yaml),
      # not by hand.
      version = "~> 0.127"
    }
  }
}
