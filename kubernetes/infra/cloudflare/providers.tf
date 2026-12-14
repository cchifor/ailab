# The API token is read from the CLOUDFLARE_API_TOKEN environment variable (export it from .env) so the
# secret never lands in a tfvars file or in state inputs. The token must be scoped to DNS + Access (and, on
# specpulse.ai, its zone settings) ONLY:
#   Account -> Access: Apps and Policies -> Edit
#   Account -> Access: Service Tokens   -> Edit
#   Account -> Access: Organizations, Identity Providers, and Groups -> Edit
#   Zone    -> DNS                       -> Edit   (the token in use covers every zone of the account, read
#                                                  2026-12-14; dns.tf's local.edge_zone_ids limits the zones written)
#   Zone (specpulse.ai only) -> Bot Management (or Zone Settings), Cache Rules, Config Rules, Zone WAF -> Edit
#                                (specpulse-zone.tf: Bot Fight Mode, the cache and configuration rules, the rate limit)
# The Organizations/IdPs/Groups scope is required by the Authelia identity provider in access.tf. It is
# easy to miss because READ on it is enough to plan: a token without it plans the IdP clean and then
# fails at apply.
# (NOT Cloudflare Tunnel — the tunnel is locally-managed in kubernetes/apps/apps/edge/cloudflared.yaml.)
provider "cloudflare" {}
