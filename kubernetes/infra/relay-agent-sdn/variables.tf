# No variable has a default. The credential comes from terraform.tfvars (gitignored), on the applying machine
# only. Everything about the network comes from vnets.yaml, which is committed and reviewed; nothing about
# the network is a variable, so a gitignored file cannot change what is created.

variable "pve_endpoint" {
  description = "Proxmox API endpoint, for example https://<host>:8006/. Owner or operator supplies it (OA1 decides where the apply runs)."
  type        = string
}

variable "pve_api_token" {
  description = "The operator identity that applies the SDN and firewall modules (OA2): '<user>@<realm>!<id>=<secret>'. Never the Relay VM agent's token; never given to CI."
  type        = string
  sensitive   = true
}

variable "pve_insecure" {
  description = "Skip TLS verification of the Proxmox API (the hosts use a self-signed certificate)."
  type        = bool
}

variable "apply_nodes" {
  description = "Second key for the apply: the hosts whose row in vnets.yaml has `apply: true`, stated on the command line, for example -var 'apply_nodes=[\"ai-node3\"]'. The plan fails unless it is exactly that set. It stops an apply from a checkout that is not the reviewed one, and makes the operator say which hosts this run creates a VNet on. An SDN apply reloads networking on EVERY host whatever this says."
  type        = set(string)
}
