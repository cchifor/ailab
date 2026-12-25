# Relay agent VMs (VM-per-agent provider): the pools and the roles. Nothing else.
#
# DRAFT for review. Not applied from a workstation (docs/runbooks/relay-agent-vm-proxmox-identity.md).
#
# Deliberately NOT in OpenTofu, and done by the operator with the runbook instead:
#   - the users and their privilege-separated API tokens (a token secret would land in state);
#   - the ACLs (they name a token that must exist first, and are set with --propagate 0);
#   - the dedicated storage id, the datacenter next-id range, the template.
#
# The privilege lists and every variable are in relay-agent-vm-scope.tf.

resource "proxmox_virtual_environment_pool" "relay_agent_vms" {
  pool_id = var.relay_agent_vm_pool_id
  comment = "Relay agent VMs and their holder VMs (managed by OpenTofu). The template is never a member."
}

resource "proxmox_virtual_environment_pool" "relay_agent_vms_test" {
  pool_id = var.relay_agent_vm_test_pool_id
  comment = "Relay agent VM live tests S22-S25 (managed by OpenTofu). Removed with the test token."
}

# One role per ACL path. A role that names a privilege the host does not know cannot be created,
# so read the host's privilege list first (runbook, "Before anything").
resource "proxmox_virtual_environment_role" "relay_agent_vm" {
  for_each = local.relay_agent_vm_roles

  role_id    = each.key
  privileges = each.value
}

output "relay_agent_vm_pools" {
  description = "Pool ids created for the Relay agent VMs."
  value = {
    production = proxmox_virtual_environment_pool.relay_agent_vms.pool_id
    test       = proxmox_virtual_environment_pool.relay_agent_vms_test.pool_id
  }
}
