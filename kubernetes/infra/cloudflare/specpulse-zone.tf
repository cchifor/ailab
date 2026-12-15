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
# cloudflare_bot_management, Cache Rules, Config Rules and Zone WAF for the three rulesets (one per phase), all on
# specpulse.ai. Cloudflare's Cache Rules API page also lists the account's Account Rulesets and Account Filter Lists;
# the token lacks them (2026-12-14), and phase 4's settings apply decides (the runbook, step 2). Each ruleset is the
# zone's ENTRYPOINT for its phase and declares one rule. If the zone already has an entrypoint (made in the
# dashboard), do NOT import it: adopting it would make the apply delete its other rules. Stop for a reviewed migration
# first (phase 4, step 2 lists the zone's rulesets before the first apply; on 2026-12-14 it had no zone entrypoint).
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
  specpulse_auth_start_limit           = { requests = 5, period = 10, mitigation = 10 }
  specpulse_auth_start_characteristics = ["cf.colo.id", "ip.src"]
  # The cache and configuration rules' parameters: the bypass, and no browser check, the lowest security level and
  # no HTML or script rewriting. The rulesets below set them, and the live check compares each one.
  specpulse_cache_parameters = { cache = false }
  specpulse_config_parameters = {
    bic                      = false
    security_level           = "essentially_off"
    email_obfuscation        = false
    automatic_https_rewrites = false
    rocket_loader            = false
  }
  # What each rule may carry, and nothing else (the live check refuses any other parameter or field that is set): its
  # parameters (the rate limit's block has none) and, in the rate limit, the four fields its ruleset sets.
  specpulse_reviewed_parameters = {
    cache     = join(",", sort(keys(local.specpulse_cache_parameters)))
    config    = join(",", sort(keys(local.specpulse_config_parameters)))
    ratelimit = ""
  }
  specpulse_ratelimit_fields = join(",", ["characteristics", "mitigation_timeout", "period", "requests_per_period"])
  # The three entrypoints, by phase, each with its one reviewed rule's action and expression: the rulesets below
  # take them from here, and the records' live check (specpulse_zone_live) holds what Cloudflare has to exactly these.
  specpulse_rulesets = {
    cache = {
      phase  = "http_request_cache_settings", name = "specpulse.ai cache settings"
      action = "set_cache_settings", expression = local.specpulse_auth_paths
    }
    config = {
      phase  = "http_config_settings", name = "specpulse.ai configuration settings"
      action = "set_config", expression = local.specpulse_auth_paths
    }
    ratelimit = {
      phase  = "http_ratelimit", name = "specpulse.ai rate limiting"
      action = "block", expression = "(http.request.uri.path eq \"/auth/start\")"
    }
  }
  # The edge records in this zone: none until phase 4's flip publishes the two hosts.
  specpulse_records = [for k, r in local.edge_dns.records : k if try(r.zone, local.edge_dns.zone) == "specpulse.ai"]
  # Is what this file sets LIVE on the zone, read from Cloudflare at plan time? Bot Fight Mode and JS detections off;
  # the zone's entrypoints exactly the three above: none missing, and none the module does not declare (one made in
  # the dashboard could challenge the authentication paths, and importing it would discard its rules); and in each,
  # exactly its one reviewed rule, enabled, with the reviewed action and expression, the cache rule's bypass, each
  # of the configuration rule's parameters, and the rate limit's period, threshold, mitigation timeout and
  # characteristics. And nothing else that changes what a rule does: no other parameter (an `ssl` override, a custom
  # block response), no other rate-limit field (requests_to_origin, a score; a counting_expression other than the
  # rule's own), no credential check, no rate limit on the cache or configuration rule. Unset is null or empty, and
  # for the rate limit's optional fields also false or 0 (what a provider may return for a field the API leaves out;
  # any other such value fails closed, by name). Not compared: a rule's id, ref, description and categories, which
  # are labels, and `logging`, which only decides whether a match is logged: none changes what the rule does to a
  # request. An empty entrypoint, a disabled, changed or extra rule fails it. Cloudflare's own rulesets
  # (kind "managed") are not entrypoints of the zone. dns.tf refuses a record in the zone without it, so the records
  # can be planned only once this file has been applied on its own (phase 4, step 2): a plan that would create them
  # together with these settings, or without them, is refused, whatever it targets. Each check has a name
  # (specpulse_live_checks), and dns.tf's refusal lists the failing ones. Read only once the zone has a record, so
  # plans before the flip, and after its rollback, never call these APIs. After the flip EVERY plan of the module
  # reads them, one targeted at a chifor.me record included: dns.tf's guard on each record refers to the check, so
  # -target takes these reads along. A read that fails fails that plan too. Each expression is compared with its
  # whitespace collapsed.
  specpulse_live_entrypoints = toset([
    for r in try(data.cloudflare_rulesets.specpulse_live[0].rulesets, []) : "${r.phase} ${r.name}" if r.kind == "zone"
  ])
  specpulse_live_ids = { for k, rs in local.specpulse_rulesets : k => [
    for r in try(data.cloudflare_rulesets.specpulse_live[0].rulesets, []) : r.id
    if r.kind == "zone" && r.phase == rs.phase && r.name == rs.name
  ] }
  specpulse_live_rules = { for k, d in data.cloudflare_ruleset.specpulse_live : k => d.rules }
  specpulse_live_rule  = { for k, rs in local.specpulse_rulesets : k => try(local.specpulse_live_rules[k][0], null) }
  # Every check by name: true when Cloudflare has what this file sets.
  specpulse_live_checks = merge(
    {
      bot_fight_mode_off = try(data.cloudflare_bot_management.specpulse_live[0].fight_mode, null) == false
      js_detections_off  = try(data.cloudflare_bot_management.specpulse_live[0].enable_js, null) == false
      entrypoints_exact  = local.specpulse_live_entrypoints == toset([for rs in values(local.specpulse_rulesets) : "${rs.phase} ${rs.name}"])
    },
    merge([for k, rs in local.specpulse_rulesets : {
      "${k}_one_rule" = length(try(local.specpulse_live_rules[k], [])) == 1
      "${k}_enabled"  = try(local.specpulse_live_rule[k].enabled, null) == true
      "${k}_action"   = try(local.specpulse_live_rule[k].action, null) == rs.action
      "${k}_expression" = (try(trimspace(replace(local.specpulse_live_rule[k].expression, "/\\s+/", " ")), null)
      == trimspace(replace(rs.expression, "/\\s+/", " ")))
      "${k}_params_reviewed_only" = (join(",", try(sort([for p, v in local.specpulse_live_rule[k].action_parameters : p
        if v != null && try(length(v) > 0, true) && try(anytrue([for x in values(v) : x != null]), true)
      ]), [])) == local.specpulse_reviewed_parameters[k])
      "${k}_no_credential_check" = length(try([for f, v in local.specpulse_live_rule[k].exposed_credential_check : f
      if v != null && v != ""], [])) == 0
    }]...),
    { for k in ["cache", "config"] : "${k}_no_ratelimit" => length(try([for f, v in local.specpulse_live_rule[k].ratelimit : f
    if v != null && v != false && v != 0 && try(length(v) > 0, true)], [])) == 0 },
    { for p, v in local.specpulse_cache_parameters : "cache_param_${p}" => try(local.specpulse_live_rule.cache.action_parameters[p], null) == v },
    { for p, v in local.specpulse_config_parameters : "config_param_${p}" => try(local.specpulse_live_rule.config.action_parameters[p], null) == v },
    {
      ratelimit_period              = try(local.specpulse_live_rule.ratelimit.ratelimit.period, null) == local.specpulse_auth_start_limit.period
      ratelimit_requests_per_period = try(local.specpulse_live_rule.ratelimit.ratelimit.requests_per_period, null) == local.specpulse_auth_start_limit.requests
      ratelimit_mitigation_timeout  = try(local.specpulse_live_rule.ratelimit.ratelimit.mitigation_timeout, null) == local.specpulse_auth_start_limit.mitigation
      ratelimit_characteristics = (try(sort(local.specpulse_live_rule.ratelimit.ratelimit.characteristics), null)
      == sort(local.specpulse_auth_start_characteristics))
      ratelimit_fields_reviewed_only = (join(",", try(sort([for p, v in local.specpulse_live_rule.ratelimit.ratelimit : p
        if p != "counting_expression" && v != null && v != false && v != 0 && try(length(v) > 0, true)]), []))
      == local.specpulse_ratelimit_fields)
      ratelimit_counting_expression = contains(["", trimspace(replace(local.specpulse_rulesets.ratelimit.expression, "/\\s+/", " "))],
      trimspace(replace(try(coalesce(local.specpulse_live_rule.ratelimit.ratelimit.counting_expression), ""), "/\\s+/", " ")))
    },
  )
  specpulse_live_failing = sort([for name, ok in local.specpulse_live_checks : name if !ok])
  specpulse_zone_live    = length(local.specpulse_records) > 0 && length(local.specpulse_live_failing) == 0
}

# The live check by name, with the failing checks and the live rule of each entrypoint: null until the zone has a
# record. A plan the check refuses names the failing checks in its error; a plan that passes shows this.
output "specpulse_zone_live" {
  value = length(local.specpulse_records) == 0 ? null : {
    failing = local.specpulse_live_failing
    checks  = local.specpulse_live_checks
    rules   = local.specpulse_live_rule
  }
}

data "cloudflare_bot_management" "specpulse_live" {
  count   = length(local.specpulse_records) > 0 ? 1 : 0
  zone_id = local.specpulse_zone_id
}

data "cloudflare_rulesets" "specpulse_live" {
  count   = length(local.specpulse_records) > 0 ? 1 : 0
  zone_id = local.specpulse_zone_id
}

# Each of the three entrypoints that exists once, with its rules (none until the zone has a record).
data "cloudflare_ruleset" "specpulse_live" {
  for_each = { for k, ids in local.specpulse_live_ids : k => ids[0] if length(ids) == 1 }
  zone_id  = local.specpulse_zone_id
  id       = each.value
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
  name        = local.specpulse_rulesets.cache.name
  description = "No caching on the authentication paths (Keycloak and the app's sign-in routes)."
  kind        = "zone"
  phase       = local.specpulse_rulesets.cache.phase
  rules = [{
    ref               = "specpulse_auth_bypass_cache"
    description       = "Authentication paths: bypass the cache"
    expression        = local.specpulse_rulesets.cache.expression
    action            = local.specpulse_rulesets.cache.action
    action_parameters = local.specpulse_cache_parameters
    enabled           = true
  }]
}

resource "cloudflare_ruleset" "specpulse_config" {
  zone_id     = local.specpulse_zone_id
  name        = local.specpulse_rulesets.config.name
  description = "No challenge and no content rewriting on the authentication paths."
  kind        = "zone"
  phase       = local.specpulse_rulesets.config.phase
  rules = [{
    ref               = "specpulse_auth_no_challenge"
    description       = "Authentication paths: no browser check, lowest security level, no HTML or script rewriting"
    expression        = local.specpulse_rulesets.config.expression
    action            = local.specpulse_rulesets.config.action
    action_parameters = local.specpulse_config_parameters
    enabled           = true
  }]
}

resource "cloudflare_ruleset" "specpulse_ratelimit" {
  zone_id     = local.specpulse_zone_id
  name        = local.specpulse_rulesets.ratelimit.name
  description = "Per-client limit on starting a sign-in or sign-up."
  kind        = "zone"
  phase       = local.specpulse_rulesets.ratelimit.phase
  rules = [{
    ref         = "specpulse_auth_start_per_ip"
    description = "POST /auth/start: ${local.specpulse_auth_start_limit.requests} per ${local.specpulse_auth_start_limit.period} s per client IP"
    expression  = local.specpulse_rulesets.ratelimit.expression
    action      = local.specpulse_rulesets.ratelimit.action
    ratelimit = {
      characteristics     = local.specpulse_auth_start_characteristics
      period              = local.specpulse_auth_start_limit.period
      requests_per_period = local.specpulse_auth_start_limit.requests
      mitigation_timeout  = local.specpulse_auth_start_limit.mitigation
    }
    enabled = true
  }]
}
