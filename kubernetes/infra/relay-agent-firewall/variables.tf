# Two kinds of variable, and no default on either:
#
#   * the credential (pve_*): from terraform.tfvars, gitignored, on the applying machine only;
#   * everything else: from generated/firewall.tfvars.json, which scripts/relay_agent_firewall.py compiles from
#     the pin table (S20a), inputs.yaml (the S21a inventory) and stage.json. It is committed and reviewed.
#
# The validations below repeat the compiler's S21b rules on purpose. The compiler is what CI runs; these are
# what stops a hand-written -var or a tfvars line on the applying machine.

# ---- the credential --------------------------------------------------------------------------------------------

variable "pve_endpoint" {
  description = "Proxmox API endpoint: https://<the LAN address of a Proxmox host>:8006/, the address its certificate names. Owner or operator supplies it (OA1 decides where the apply runs)."
  type        = string

  # Each host of `pve_nodes` in inventory/hosts.yml with its address in 192.168.0.0/24 and in 192.168.2.0/24, and nothing else:
  # the hosts go one by one from the first to the second and keep their last numbers, so both stay until the last has moved. The
  # provider sends its credential to this address, and only when the certificate there names it and is from the hosts' CA:
  # `insecure = false` in providers.tf, with the CA that tofu.sh gives. A test holds the list equal to that.
  validation {
    condition = contains([
      "https://192.168.0.2:8006/",
      "https://192.168.2.2:8006/",
      "https://192.168.0.3:8006/",
      "https://192.168.2.3:8006/",
      "https://192.168.0.4:8006/",
      "https://192.168.2.4:8006/",
    ], var.pve_endpoint)
    error_message = "pve_endpoint must be https://<address>:8006/, written exactly like this, with the address of a Proxmox host of inventory/hosts.yml in 192.168.0.0/24 or in 192.168.2.0/24."
  }
}

variable "pve_api_token" {
  description = "The operator identity that applies the SDN and firewall modules (OA2): '<user>@<realm>!<id>=<secret>'. Never the Relay VM agent's token; never given to CI."
  type        = string
  sensitive   = true
}

# ---- the stage switches (stage.json) ---------------------------------------------------------------------------

variable "datacenter" {
  description = "cluster.fw [OPTIONS]. S21b: enable false, every policy ACCEPT."
  type = object({
    enable         = bool
    policy_in      = string
    policy_out     = string
    policy_forward = string
  })

  validation {
    condition = (
      var.datacenter.policy_in == "ACCEPT" &&
      var.datacenter.policy_out == "ACCEPT" &&
      var.datacenter.policy_forward == "ACCEPT"
    )
    error_message = "Every datacenter policy is ACCEPT until S21d. A DROP here with the firewall on would cut corosync and the control planes' NFS, which stops etcd."
  }
}

variable "allow_datacenter_enable" {
  description = "Second key for the datacenter enable. False in S21b; only the S21c runbook, in its announced window with the dead-man timers armed, sets it. No default: the plan command states it."
  type        = bool
}

variable "host_options" {
  description = "host.fw [OPTIONS] of every Proxmox host. S21b: nf_conntrack_allow_invalid true, nftables false."
  type = object({
    enable                     = bool
    nf_conntrack_allow_invalid = bool
    nftables                   = bool
  })

  validation {
    condition     = var.host_options.nftables == false
    error_message = "The first cut stays on the iptables backend (plan S21b, SEC 11). Switching a host to the nftables backend is not part of this module."
  }

  validation {
    condition     = var.host_options.nf_conntrack_allow_invalid == true
    error_message = "nf_conntrack_allow_invalid stays 1 for the first enable (plan S21b, SEC 11): without it the host drops packets conntrack calls invalid, which asymmetric cluster traffic can be."
  }
}

# ---- compiled from the inventory and the pin table -------------------------------------------------------------

variable "pve_nodes" {
  description = "The Proxmox host names (inventory/hosts.yml, pve_nodes). One host.fw each."
  type        = list(string)

  validation {
    condition     = length(var.pve_nodes) > 0 && length(distinct(var.pve_nodes)) == length(var.pve_nodes)
    error_message = "pve_nodes must list each Proxmox host once."
  }
}

variable "ipsets" {
  description = "The cluster IP sets: management, vm-agent-nodes, cluster-links, storage-peers and agent-public-v4."
  type = map(object({
    comment = string
    cidrs = list(object({
      cidr    = string
      nomatch = bool
      comment = string
    }))
  }))

  validation {
    condition = alltrue([
      for name in ["management", "vm-agent-nodes", "cluster-links", "storage-peers", "agent-public-v4"] :
      contains(keys(var.ipsets), name)
    ])
    error_message = "ipsets must hold management, vm-agent-nodes, cluster-links, storage-peers and agent-public-v4: the rules name them."
  }

  validation {
    condition     = alltrue([for set in values(var.ipsets) : alltrue([for c in set.cidrs : !endswith(c.cidr, "/0")])])
    error_message = "An IP set cannot hold a /0 (hash:net). agent-public-v4 is written as 0.0.0.0/1 and 128.0.0.0/1."
  }
}

variable "host_rules" {
  description = "cluster.fw [RULES]: the accepts every host needs before a policy may become DROP (corosync, 22, 8006, migration, the NAS). Accepts only."
  type = list(object({
    type    = string
    action  = string
    source  = optional(string)
    dest    = optional(string)
    proto   = optional(string)
    dport   = optional(string)
    log     = string
    comment = string
  }))

  validation {
    condition     = alltrue([for r in var.host_rules : r.action == "ACCEPT"])
    error_message = "A host rule in this stage is an ACCEPT. A host DROP belongs to S21d, one host at a time."
  }
}

variable "agent_group" {
  description = "The relay-agent-egress security group, in the order of plan A5. The agent VM template attaches it by name."
  type = object({
    name    = string
    comment = string
    rules = list(object({
      type    = string
      action  = string
      dest    = optional(string)
      proto   = optional(string)
      dport   = optional(string)
      log     = string
      comment = string
    }))
  })

  validation {
    condition     = var.agent_group.name == "relay-agent-egress"
    error_message = "The group is relay-agent-egress: the template, the provider's verifier and the host guard all name it."
  }

  validation {
    condition     = alltrue([for r in var.agent_group.rules : r.type == "out"])
    error_message = "The group holds egress rules only. Ingress to an agent VM is deny-all."
  }

  validation {
    condition     = alltrue([for r in var.agent_group.rules : r.action != "ACCEPT" || r.dest != null])
    error_message = "Every ACCEPT in the group names an IPv4 destination (plan A5): an allow with no destination would also match IPv6 and the host's link-local address."
  }

  validation {
    condition = (
      length(var.agent_group.rules) > 0 &&
      try(var.agent_group.rules[0].action == "DROP" && var.agent_group.rules[0].dest == "::/0", false)
    )
    error_message = "The first rule of the group is the IPv6 drop."
  }
}

variable "relay_agent_egress_sha256" {
  description = "The canonical hash of the group and the agent-public-v4 set, as scripts/relay_agent_firewall.py computes it. D14's host guard pins it."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.relay_agent_egress_sha256))
    error_message = "relay_agent_egress_sha256 must be a lowercase sha256."
  }
}
