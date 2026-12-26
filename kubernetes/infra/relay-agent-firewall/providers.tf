# The identity that applies this module is a separate operator credential (plan S20b, OA2): the owner mints
# it, or approves the mint. It is never given to CI, to Relay or to a dev-worker, and it is not the Relay VM
# agent's token. It is NOT `tofu@pve!tofu` unless the owner says so in OA2.
#
# The certificate of the API is verified. The literal below is not enough for it: run plan, apply and destroy through
# tofu.sh only, which removes the provider's own environment variables and gives it the CA of
# ../relay-agent-identity/host-facts.yaml.
#
# No ssh{} block, unlike the VM modules: every resource here is an API call. Nothing is uploaded to a host.
provider "proxmox" {
  endpoint  = var.pve_endpoint
  api_token = var.pve_api_token
  insecure  = false
}
