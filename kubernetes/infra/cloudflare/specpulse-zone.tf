# Zone settings for specpulse.ai (plans/2026-12-14-specpulse-hosted-signin.md, phase 4). The zone carries the hosted
# SpecPulse sign-in: the app at specpulse.ai and its Keycloak at auth.specpulse.ai, both through the tunnel. Their
# records are dns.tf's, from the edge registry. This file holds only what Cloudflare does to their traffic before
# cloudflared:
#   - Bot Fight Mode off, zone-wide. The free plan cannot skip it per path, and its challenges would break Google's
#     redirect to the broker endpoint and Keycloak's form POST to /auth/callback.
#   - On the authentication paths (local.specpulse_auth_paths): no cache, no challenge, no content rewriting.
#   - One rate limit: POST /auth/start (both intents, signin and signup), per client IP.
#
# Token: besides DNS edit, every one of these, Edit (providers.tf and README.md name each): Bot Management for
# cloudflare_bot_management, Cache Rules, Config Rules and Zone WAF for the three rulesets (one per phase), and
# Account Rulesets and Account Filter Lists, which Cloudflare's Cache Rules API page requires. Each ruleset is the
# zone's ENTRYPOINT for its phase. If the zone already has one (made in the dashboard), creation fails: import it
# first (`tofu import cloudflare_ruleset.<name> zones/<zone_id>/<ruleset_id>`). Never create a second ruleset in its
# place.
locals {
  specpulse_zone_id = local.edge_zone_ids["specpulse.ai"]
  # Keycloak (all of auth.specpulse.ai), and the app's sign-in and sign-out routes (cchifor/specpulse
  # src/specpulse/hosted/gateway.py at 2e90a8b): /login, /signup, /auth/start, /auth/go, /auth/ready,
  # /auth/callback, /logout, /api/v1/commands/logout.
  specpulse_auth_paths = join(" or ", [
    "(http.host eq \"auth.specpulse.ai\")",
    "(http.host eq \"specpulse.ai\" and (starts_with(http.request.uri.path, \"/auth/\") or http.request.uri.path in {\"/login\" \"/signup\" \"/logout\" \"/api/v1/commands/logout\"}))",
  ])
  # The free plan's rate limiting: one rule, a 10 s period, a 10 s mitigation, counted per colo and client IP, and a
  # path-only expression (no method or host predicate). Five starts in 10 s per address: a person double-clicking
  # still passes, a loop that floods Keycloak with new logins does not. Several people behind one NAT address
  # share the budget.
  specpulse_auth_start_limit = { requests = 5, period = 10, mitigation = 10 }
}

resource "cloudflare_bot_management" "specpulse" {
  zone_id    = local.specpulse_zone_id
  fight_mode = false
  # No JavaScript detections either: they inject a script into HTML responses, and the sign-in pages carry a
  # strict Content-Security-Policy (Keycloak's and the app's).
  enable_js = false
}

resource "cloudflare_ruleset" "specpulse_cache" {
  zone_id     = local.specpulse_zone_id
  name        = "specpulse.ai cache settings"
  description = "No caching on the authentication paths (Keycloak and the app's sign-in routes)."
  kind        = "zone"
  phase       = "http_request_cache_settings"
  rules = [{
    ref               = "specpulse_auth_bypass_cache"
    description       = "Authentication paths: bypass the cache"
    expression        = local.specpulse_auth_paths
    action            = "set_cache_settings"
    action_parameters = { cache = false }
    enabled           = true
  }]
}

resource "cloudflare_ruleset" "specpulse_config" {
  zone_id     = local.specpulse_zone_id
  name        = "specpulse.ai configuration settings"
  description = "No challenge and no content rewriting on the authentication paths."
  kind        = "zone"
  phase       = "http_config_settings"
  rules = [{
    ref         = "specpulse_auth_no_challenge"
    description = "Authentication paths: no browser check, lowest security level, no HTML or script rewriting"
    expression  = local.specpulse_auth_paths
    action      = "set_config"
    action_parameters = {
      bic                      = false
      security_level           = "essentially_off"
      email_obfuscation        = false
      automatic_https_rewrites = false
      rocket_loader            = false
    }
    enabled = true
  }]
}

resource "cloudflare_ruleset" "specpulse_ratelimit" {
  zone_id     = local.specpulse_zone_id
  name        = "specpulse.ai rate limiting"
  description = "Per-client limit on starting a sign-in or sign-up."
  kind        = "zone"
  phase       = "http_ratelimit"
  rules = [{
    ref         = "specpulse_auth_start_per_ip"
    description = "POST /auth/start: ${local.specpulse_auth_start_limit.requests} per ${local.specpulse_auth_start_limit.period} s per client IP"
    expression  = "(http.request.uri.path eq \"/auth/start\")"
    action      = "block"
    ratelimit = {
      characteristics     = ["cf.colo.id", "ip.src"]
      period              = local.specpulse_auth_start_limit.period
      requests_per_period = local.specpulse_auth_start_limit.requests
      mitigation_timeout  = local.specpulse_auth_start_limit.mitigation
    }
    enabled = true
  }]
}
