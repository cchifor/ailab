# The API token is read from the CLOUDFLARE_API_TOKEN environment variable (export it from .env) so the
# secret never lands in a tfvars file or in state inputs. The token must be scoped to DNS + Access (and, on
# specpulse.ai, the bot and rule permissions below) ONLY:
#   Account -> Access: Apps and Policies -> Edit
#   Account -> Access: Service Tokens   -> Edit
#   Account -> Access: Organizations, Identity Providers, and Groups -> Edit
#   Zone    -> DNS                       -> Edit   (the token in use covers every zone of the account, read
#                                                  2026-12-14; dns.tf's local.edge_zone_ids limits the zones written)
#   Zone (specpulse.ai only) -> Bot Management -> Edit   (specpulse-zone.tf: Bot Fight Mode; Zone Settings is not
#                                                         accepted by the bot management API)
#   Zone (specpulse.ai only) -> Cache Rules     -> Edit   (the cache ruleset, http_request_cache_settings)
#   Zone (specpulse.ai only) -> Config Rules    -> Edit   (the configuration ruleset, http_config_settings)
#   Zone (specpulse.ai only) -> Zone WAF        -> Edit   (the rate-limiting ruleset, http_ratelimit)
#   Zone (specpulse.ai only) -> Zone Settings   -> Read   (not this module: the runbook's readback reads the
#                                                         security level, docs/runbooks/specpulse-hosted.md, phase 4)
#   (Cloudflare's Cache Rules API page also lists Account -> Account Rulesets and
#   Account Filter Lists -> Edit; the token lacks them, 2026-12-14, and phase 4's settings apply decides: see
#   docs/runbooks/specpulse-hosted.md, phase 4, step 2.)
# Once dns-records.json has a specpulse.ai record (the flip), EVERY plan of this module reads that zone's bot
# management and rulesets with the four specpulse.ai permissions above, a plan targeted at a chifor.me record
# included (specpulse-zone.tf's live check, which each record's guard refers to): a token without them fails it.
# The Organizations/IdPs/Groups scope is required by the Authelia identity provider in access.tf. It is
# easy to miss because READ on it is enough to plan: a token without it plans the IdP clean and then
# fails at apply.
# (NOT Cloudflare Tunnel — the tunnel is locally-managed in kubernetes/apps/apps/edge/cloudflared.yaml.)
provider "cloudflare" {}
