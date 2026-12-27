# The identity that applies this module is T-vm: the privilege-separated token `iac-vm` of
# ../relay-agent-identity/identity.yaml, minted by the one-time owner bootstrap and read by the in-cluster
# applier from OpenBao (af/relay-agent-iac/pve-vm). It is never a CI secret and never on a workstation. This
# module consumes the token; it creates no user, token, role, ACL or pool.
#
# Endpoint and token, and nothing else. There is NO ssh{} block: every resource here is an API call. The one
# thing the provider could only do over SSH, uploading a snippet, is not done here: the build seed is written
# on the node by the host tier (ansible/roles/relay_agent_vm_build_seed) and only named in main.tf.
provider "proxmox" {
  endpoint  = var.pve_endpoint
  api_token = var.pve_api_token
  insecure  = var.pve_insecure
}
