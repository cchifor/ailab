terraform {
  required_version = ">= 1.6.0"
  required_providers {
    proxmox = {
      source = "bpg/proxmox"
      # The resource and attribute names in main.tf were read in the provider's documentation at the tag
      # v0.125.1, the version the plan records on the estate (the runbook lists the pages). `tofu validate` in CI
      # (.gitea/workflows/relay-agent-sdn.yaml) is what proves the names.
      #
      # ONE constraint for the two modules the operator identity applies: the same as
      # kubernetes/infra/relay-agent-firewall, and as kubernetes/infra/ and the runners. A test holds the two
      # in step (scripts/tests/test_relay_agent_sdn.py). .terraform.lock.hcl beside this file says which version it
      # is: CI inits with -lockfile=readonly and the applier with `upgradeOnInit: false`, so what CI validates is applied.
      # The short `proxmox_sdn_*` names are used: at v0.125.1 the `proxmox_virtual_environment_sdn_*` names are
      # already marked deprecated and go away in v1.0, which this constraint stays below.
      version = "~> 0.127"
    }
  }
}
