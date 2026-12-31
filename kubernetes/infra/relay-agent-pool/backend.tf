terraform {
  # Local, like every other root module here, so that the module is executor-neutral and `tofu validate` needs
  # no backend. The in-cluster applier replaces it with its own backend (a Kubernetes Secret per workspace,
  # encrypted client-side). A separate root module => its own state: a plan of the test VM never plans the SDN or
  # the template. The state holds no secret: this module creates no token and passes none to a guest.
  backend "local" {}
}
