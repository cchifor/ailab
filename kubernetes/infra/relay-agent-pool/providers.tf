# The identity that applies this module is T-vm: the privilege-separated token `iac-vm` of
# ../relay-agent-identity/identity.yaml, the same as ../relay-agent-template. It is read by the in-cluster
# applier from OpenBao (af/relay-agent-iac/pve-vm); it is never a CI secret and never on a workstation. This
# module consumes the token; it creates no user, token, role, ACL or pool.
#
# Endpoint and token, and nothing else. There is NO ssh{} block: every resource here is an API call.
provider "proxmox" {
  endpoint  = var.pve_endpoint
  api_token = var.pve_api_token
  insecure  = var.pve_insecure
}
