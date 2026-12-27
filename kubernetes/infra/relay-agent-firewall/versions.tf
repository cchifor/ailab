terraform {
  required_version = ">= 1.6.0"
  required_providers {
    proxmox = {
      source = "bpg/proxmox"
      # Keep in step with the other bpg/proxmox stacks, and EQUAL to kubernetes/infra/relay-agent-sdn, which
      # the same operator identity applies (scripts/tests/test_relay_agent_sdn.py compares the two). The
      # resource and attribute names in main.tf were read in the provider's documentation at v0.125.1 (the
      # version the plan records on the estate). `tofu validate` runs in CI, in .gitea/workflows/relay-agent-sdn.yaml,
      # with -lockfile=readonly, so against the version that .terraform.lock.hcl beside this file names.
      # proxmox_virtual_environment_node_firewall is deprecated in favour of proxmox_node_firewall and goes
      # away in v1.0; this constraint stays below that.
      version = "~> 0.127"
    }
  }
}
