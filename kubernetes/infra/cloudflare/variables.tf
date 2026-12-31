variable "cloudflare_account_id" {
  description = "Cloudflare account id that owns the Zero Trust org + the chifor.me zone."
  type        = string
}

variable "zone_id" {
  description = "Cloudflare zone id for chifor.me (the edge registry's default zone; other zones' ids are in dns.tf local.edge_zone_ids)."
  type        = string
}

variable "tunnel_id" {
  description = "The locally-managed cloudflared tunnel UUID. Owned by kubernetes/apps/apps/edge/cloudflared.yaml (git+Flux) — NOT created here. The edge registry (kubernetes/edge/hostnames.yaml tunnel_id) must name the same tunnel: dns.tf checks it."
  type        = string
  default     = "f93d9a6a-5172-43d3-8bef-13460ea7607b"
}

variable "registry_ip" {
  description = "LAN IP of the Zot registry LXC (kubernetes/infra/registry-lxc). registry.chifor.me is an A record pointing here, DNS-only (grey-cloud) so Talos nodes resolve it to the LAN IP and pull directly over its LE cert — NOT via the tunnel (Cloudflare can't reach a private IP)."
  type        = string
  default     = "192.168.2.36" # Infra (VLAN 2) since the C2 move, 2026-12-30; 192.168.0.36 before
}

variable "enable_api_access_gate" {
  description = "Create the Cloudflare Access service-token gate on api.chifor.me (access.tf). Keep FALSE until the CF-Access-Client-Id/Secret headers are wired into EVERY api.chifor.me caller (the Strive platform + any script) — otherwise they 401 at the edge. Left false so `tofu plan` stays clean; flip to true, `tofu apply`, then read the creds via `tofu output`."
  type        = bool
  default     = false
}

variable "authelia_access_client_secret" {
  description = "PLAINTEXT OIDC client secret for the `cloudflare-access` client in Authelia (kubernetes/apps/apps/auth/authelia-config.yaml carries only its pbkdf2 hash). Set it in terraform.tfvars (gitignored); it is also escrowed at af/estate/cloudflare, field access_oidc_client_secret. EMPTY (the default) leaves the Authelia identity provider uncreated so `tofu plan` stays clean until you opt in — the same pattern as enable_api_access_gate. Access keeps One-time PIN either way."
  type        = string
  sensitive   = true
  default     = ""
  # nullable = false, because the gate is `!= ""` and an explicit `null` would pass it: `null != ""`
  # is true, so a null would select one instance and hand the provider an empty client secret. With a
  # non-null default, `nullable = false` makes an explicit null resolve to "" and disable the IdP,
  # which is the safe reading of "no secret".
  nullable = false
}

variable "tunnel_record_comments" {
  description = "Per-hostname free-text comment on the tunnel CNAME (Cloudflare DNS record comment). Only records that already carry one need an entry; the rest stay without."
  type        = map(string)
  default = {
    router = "LLM Router; ingress managed by AILab Flux; bearer-authenticated APIs" # set out of band 2026-09-21 with the record; adopted by the import
    muse   = "Muse Stream on ailab; managed by ailab OpenTofu"                      # set out of band 2026-09-24 with the record; adopted by muse-import.tf
  }
}
