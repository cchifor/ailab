terraform {
  # Local state (kubernetes/infra/relay-agent-sdn/terraform.tfstate, gitignored), like every other root module
  # here. A separate root module => its own state and its own lock, so an SDN plan never plans a VM, the
  # firewall (../relay-agent-firewall, S21b) or the pools (tofu/). The state holds no secret: this module
  # creates no token.
  backend "local" {}
}
