terraform {
  # Local state (kubernetes/infra/relay-agent-firewall/terraform.tfstate, gitignored), like every other root
  # module here. A separate root module => its own state and its own lock, so a firewall plan never plans a VM,
  # the SDN zone (S20b) or the pools (tofu/). The state holds no secret: this module creates no token.
  backend "local" {}
}
