terraform {
  required_version = ">= 1.6.0"
  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = "~> 0.125" # same pin as the Talos (infra/), retired ai-lxc, and runners modules
    }
  }
}
