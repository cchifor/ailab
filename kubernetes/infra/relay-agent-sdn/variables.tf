# No variable has a value here, and none comes from a tfvars file. The in-cluster applier supplies all four:
# the endpoint, the TLS switch and `apply_nodes` from its Terraform object (reviewed, in Git), and the token
# from its environment (TF_VAR_pve_api_token, read from OpenBao). Everything about the network comes from
# vnets.yaml, which is committed and reviewed; nothing about the network is a variable, so nothing outside
# Git can change what is created.

variable "pve_endpoint" {
  description = "Proxmox API endpoint, for example https://<host>:8006/. From the applier's Terraform object."
  type        = string
}

variable "pve_api_token" {
  description = "T-sdn, the token of the SDN workspace and of nothing else: '<user>@<realm>!<id>=<secret>'. The owner bootstrap mints it (identity.yaml, token iac-sdn); the applier reads it from its environment. Never the VM token, never the Relay VM agent's token, never a CI secret, never in a file."
  type        = string
  sensitive   = true
}

variable "pve_insecure" {
  description = "Always false: the certificate of the Proxmox API is verified, the runner has the hosts' CA."
  type        = bool

  validation {
    condition     = var.pve_insecure == false
    error_message = "pve_insecure must be false: the certificate of the Proxmox API is always verified."
  }
}

variable "apply_nodes" {
  description = "Second key for the apply: the hosts whose row in vnets.yaml has `apply: true`, stated in the applier's Terraform object (`vars`), for example [\"ai-node3\"]. The plan fails unless it is exactly that set, so a change of vnets.yaml alone never creates a VNet: the same pull request must name the host here too. An SDN apply reloads networking on EVERY host whatever this says."
  type        = set(string)
}
