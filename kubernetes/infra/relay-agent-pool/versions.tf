terraform {
  required_version = ">= 1.6.0"
  required_providers {
    proxmox = {
      source = "bpg/proxmox"
      # ONE constraint for the agent VM modules: the same as ../relay-agent-sdn, ../relay-agent-firewall and
      # ../relay-agent-template (scripts/tests/test_relay_agent_tofu_modules.py holds them in step).
      #
      # The resource, data source and attribute names in main.tf are those of the provider's own schema: on
      # 2026-12-27 scripts/tests/relay_agent_template_plan.py planned this module with OpenTofu 1.12.2 and the
      # provider v0.127.0 that .terraform.lock.hcl pins. Proxmox was a mock there; what a real one answers is still
      # open. .gitea/workflows/relay-agent-sdn.yaml runs the same after `tofu validate`. The lock file is committed;
      # when a pull request changes a module, .gitea/workflows/relay-agent-site-render.yaml makes it anew and keeps
      # the provider version that is there. Nobody writes it by hand.
      version = "~> 0.127"
    }
  }
}
