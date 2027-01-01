# One DNS record per edge host (ADR 0040, docs/standards/edge-ingress.md section 4). The records come
# from kubernetes/edge/dns-records.json, which scripts/edge/render.py GENERATES from the registry
# kubernetes/edge/hostnames.yaml after validating it (`just edge-render`). This module does not
# re-derive modes: render.py's effective_mode() is the one implementation, shared with the proxy's
# Caddyfile, so DNS and the proxy cannot disagree about a host.
#
#   tunnel   proxied CNAME -> <tunnel>.cfargotunnel.com   (Cloudflare's edge, then cloudflared)
#   direct   DNS-only CNAME -> the direct target chifor.me (local.direct_target, whatever the host's
#            own zone: a direct host at another zone's apex would otherwise be a CNAME to itself), whose
#            A record the home gateway's DDNS keeps on the WAN address (that A record must stay
#            DNS-only). Resolvers see the CNAME and the apex's A record (Cloudflare flattens only the
#            apex by default). The gateway forwards 443 to the edge proxy's VIP.
#   private  DNS-only A -> the VIP, the registry's `vip` (resolves anywhere, reachable only on the LAN/VPN)
#
# ZONES: a record lives in its host's zone (`zone` in the record, else the registry's default zone
# chifor.me) and is named by its `fqdn` (else <id>.chifor.me), so the records of hosts that declare
# neither keep their names and addresses. local.edge_zone_ids maps each zone that holds a record to its Cloudflare
# zone id; a registry zone of unpublished hosts only (sandbox.chifor.me, which is not a Cloudflare zone) needs none.
# PUBLISH: a registry host with `publish: false` (a staging state: the edge serves it to its source
# tiers on the direct listener only) has NO record; guard 3 refuses one, on the output and per record.
#
# BLOCKING GUARDS: preconditions, which fail the plan (a `check` block would only warn). The artifact
# guards run in two places: on the output edge_dns_artifact, which every UNtargeted plan evaluates
# however many records there are (an emptied map has no record to carry them), and on every record,
# which is what a `-target` plan keeps (it prunes an output with no resource ancestors).
#   1. the file carries the sha256 of the registry as committed (a registry change without
#      `just edge-render`, which refuses an invalid registry, never reaches Cloudflare);
#   2. it carries a sha256 over that registry AND its records, recomputed here, so a record edited,
#      added or dropped by hand fails even with the registry hash intact;
#   3. its hostnames are exactly the registry's PUBLISHED hosts (none for a `publish: false` host);
#   4. its default zone and tunnel are this module's, and every record's zone is in local.edge_zone_ids;
#   5. (per record only) every record has exactly one of the three shapes above, is a published host's,
#      and is named inside its own zone;
#   6. every record's zone and name are the ones the REGISTRY gives that host (local.edge_expected_names,
#      derived here, not read from the file): the hashes are self-reported, so without this an artifact
#      with recomputed hashes could point a published key at an unpublished name.
# The hashes are self-reported by the file. They catch a stale render and an edit made by hand; they
# are not a signature. Parity with the renderer itself is enforced by CI's `render.py --check` on every
# push (it regenerates the file and refuses any difference) and by `just edge-dns-plan/-apply`, which
# run the same check before tofu; the runbook applies from merged commits.
#
# A mode change between a CNAME and an A record REPLACES the record: provider 5.24.0 plans the type
# change as delete-then-create (seen 2026-10-27, `replace_paths: [["type"]]`), and the two types cannot
# coexist on one name, so create_before_destroy would collide: a few seconds of NXDOMAIN. Rehearse it on
# edge-canary before any real host moves (docs/runbooks/edge-ingress.md, "Rehearse a mode change").
#
# SECURITY (Access-gated hosts): while such a host is in tunnel mode its record must not resolve
# before its Access application exists, so the records keep the depends_on below; a partial or
# failed apply leaves a NEW record absent (fail-safe). The registry refuses to put an Access-gated
# host in direct mode without Authelia in front (render.py validate()).
# The direct target's own records. Direct hosts are DNS-only CNAMEs to it, so they are direct only while it
# is DNS-only too: proxied, every direct host would quietly run through Cloudflare again. The gateway's
# DDNS keeps its A record (the chifor.me apex) on the WAN address; this module reads it and never manages it.
data "cloudflare_dns_records" "apex" {
  zone_id = var.zone_id
  name    = { exact = local.direct_target }
}

locals {
  apex_addresses = [for r in data.cloudflare_dns_records.apex.result : r if contains(["A", "AAAA"], r.type)]
  apex_direct_ok = (length([for r in local.apex_addresses : r if r.type == "A"]) > 0
  && alltrue([for r in local.apex_addresses : !r.proxied]))
  edge_registry = replace(file("${path.module}/../../edge/hostnames.yaml"), "\r", "")
  # the hosts that have a record: every registry host but those with `publish: false`
  edge_registry_hosts = [for k, h in yamldecode(local.edge_registry).hosts : k if try(h.publish, true)]
  edge_dns            = jsondecode(file("${path.module}/../../edge/dns-records.json"))
  tunnel_target       = "${var.tunnel_id}.cfargotunnel.com"
  # Each published host's zone and name, derived HERE from the registry as render.py's zone_of() and fqdn()
  # derive them (zone: the host's, else the default; name: the host's, else its id; "@" is the zone apex).
  # Guard 6 holds every record to these, so an artifact that keeps a published key but gives it another name
  # or zone (an unpublished host's, say) fails, whatever hashes it carries.
  edge_registry_doc = yamldecode(local.edge_registry)
  edge_expected_names = {
    for k, h in local.edge_registry_doc.hosts : k => {
      zone = try(h.zone, local.edge_registry_doc.zone)
      fqdn = (try(h.name, k) == "@" ? try(h.zone, local.edge_registry_doc.zone)
      : "${try(h.name, k)}.${try(h.zone, local.edge_registry_doc.zone)}")
    } if try(h.publish, true)
  }
  # Zone name -> Cloudflare zone id (ids are not secrets). The token has DNS edit on every zone of the
  # account (read 2026-12-14), so this map, not the token, is what limits the zones this module writes.
  edge_zone_ids = {
    "chifor.me"    = var.zone_id
    "specpulse.ai" = "d1529cf706dc047f91da5c71abe722f6"
  }
  # The direct-mode CNAME target, independent of any host's zone (kubernetes/edge/hostnames.yaml direct_target).
  direct_target = "chifor.me"
}

output "edge_dns_artifact" {
  description = "The sha256 binding kubernetes/edge/dns-records.json to the registry it was rendered from."
  value       = local.edge_dns.binding_sha256

  precondition {
    condition     = local.edge_dns.registry_sha256 == sha256(local.edge_registry)
    error_message = "kubernetes/edge/dns-records.json was not rendered from the committed kubernetes/edge/hostnames.yaml: run `just edge-render` (it validates the registry first) and commit both."
  }
  precondition {
    condition     = local.edge_dns.binding_sha256 == sha256("${local.edge_registry}\n${jsonencode(local.edge_dns.records)}")
    error_message = "The records in kubernetes/edge/dns-records.json are not the ones render.py wrote for this registry (edited, added or removed by hand): run `just edge-render`."
  }
  precondition {
    condition = (length(setsubtract(keys(local.edge_dns.records), local.edge_registry_hosts)) == 0
    && length(setsubtract(local.edge_registry_hosts, keys(local.edge_dns.records))) == 0)
    error_message = "kubernetes/edge/dns-records.json does not hold exactly one record per published registry host (and none for a `publish: false` one): run `just edge-render`."
  }
  precondition {
    condition = (local.edge_dns.zone == "chifor.me" && local.edge_dns.tunnel_id == var.tunnel_id
    && alltrue([for r in values(local.edge_dns.records) : contains(keys(local.edge_zone_ids), try(r.zone, local.edge_dns.zone))]))
    error_message = "kubernetes/edge/dns-records.json names another default zone or tunnel than this module (chifor.me, var.tunnel_id), or a zone missing from local.edge_zone_ids."
  }
  precondition {
    condition = alltrue([for k, r in local.edge_dns.records :
      try(local.edge_expected_names[k].zone, null) == try(r.zone, local.edge_dns.zone)
    && try(local.edge_expected_names[k].fqdn, null) == try(r.fqdn, "${k}.${local.edge_dns.zone}")])
    error_message = "kubernetes/edge/dns-records.json names a host differently from kubernetes/edge/hostnames.yaml (its zone or its name): run `just edge-render`."
  }
}

resource "cloudflare_dns_record" "edge" {
  for_each = local.edge_dns.records

  # the host's zone and name; a record without them is <id>.chifor.me in chifor.me, as before zones existed
  zone_id = local.edge_zone_ids[try(each.value.zone, local.edge_dns.zone)]
  name    = try(each.value.fqdn, "${each.key}.${local.edge_dns.zone}")
  type    = each.value.type
  content = each.value.content
  ttl     = each.value.ttl
  proxied = each.value.proxied
  # Free-text note on the record, kept per hostname (the API never returns it unless set): a
  # record adopted with a comment already on it (router, 2026-09-21) would otherwise lose it on
  # the first apply, because a missing attribute means "clear it" for this provider.
  comment = lookup(var.tunnel_record_comments, each.key, null)

  lifecycle {
    precondition {
      condition     = local.edge_dns.registry_sha256 == sha256(local.edge_registry)
      error_message = "kubernetes/edge/dns-records.json was not rendered from the committed kubernetes/edge/hostnames.yaml: run `just edge-render` (it validates the registry first) and commit both."
    }
    precondition {
      condition     = local.edge_dns.binding_sha256 == sha256("${local.edge_registry}\n${jsonencode(local.edge_dns.records)}")
      error_message = "The records in kubernetes/edge/dns-records.json are not the ones render.py wrote for this registry (edited, added or removed by hand): run `just edge-render`."
    }
    precondition {
      condition = (length(setsubtract(keys(local.edge_dns.records), local.edge_registry_hosts)) == 0
      && length(setsubtract(local.edge_registry_hosts, keys(local.edge_dns.records))) == 0)
      error_message = "kubernetes/edge/dns-records.json does not hold exactly one record per published registry host (and none for a `publish: false` one): run `just edge-render`."
    }
    precondition {
      condition = (local.edge_dns.zone == "chifor.me" && local.edge_dns.tunnel_id == var.tunnel_id
      && alltrue([for r in values(local.edge_dns.records) : contains(keys(local.edge_zone_ids), try(r.zone, local.edge_dns.zone))]))
      error_message = "kubernetes/edge/dns-records.json names another default zone or tunnel than this module (chifor.me, var.tunnel_id), or a zone missing from local.edge_zone_ids."
    }
    precondition {
      condition     = each.value.mode != "direct" || local.apex_direct_ok
      error_message = "${each.key} is direct, a DNS-only CNAME to ${local.direct_target}, but ${local.direct_target} has no DNS-only A record (it is missing or proxied), so it would not be direct: fix the apex (the gateway's DDNS) or keep the host in tunnel mode."
    }
    precondition {
      condition = (
        (each.value.mode == "tunnel" && each.value.type == "CNAME" && each.value.proxied && each.value.content == local.tunnel_target && each.value.ttl == 1)
        || (each.value.mode == "direct" && each.value.type == "CNAME" && !each.value.proxied && each.value.content == local.direct_target
        && try(each.value.fqdn, "${each.key}.${local.edge_dns.zone}") != local.direct_target)
        || (each.value.mode == "private" && each.value.type == "A" && !each.value.proxied && each.value.content == local.edge_dns.vip)
      )
      error_message = "kubernetes/edge/dns-records.json: ${each.key} has no valid tunnel, direct or private record shape."
    }
    # a record only for a published host, on the record itself: a `-target` plan of one record keeps it
    precondition {
      condition     = contains(local.edge_registry_hosts, each.key)
      error_message = "${each.key} is not a published registry host (absent, or `publish: false`): it must have no Cloudflare record."
    }
    # named inside its own zone (the apex, or a name under it)
    precondition {
      condition = (try(each.value.fqdn, "${each.key}.${local.edge_dns.zone}") == try(each.value.zone, local.edge_dns.zone)
      || endswith(try(each.value.fqdn, "${each.key}.${local.edge_dns.zone}"), ".${try(each.value.zone, local.edge_dns.zone)}"))
      error_message = "kubernetes/edge/dns-records.json: the name of ${each.key} is not inside its zone."
    }
    # guard 6, on the record itself: the zone and the name the registry gives this published host
    precondition {
      condition = (try(local.edge_expected_names[each.key].zone, null) == try(each.value.zone, local.edge_dns.zone)
      && try(local.edge_expected_names[each.key].fqdn, null) == try(each.value.fqdn, "${each.key}.${local.edge_dns.zone}"))
      error_message = "kubernetes/edge/dns-records.json: ${each.key} is not named as kubernetes/edge/hostnames.yaml names it (zone ${try(local.edge_expected_names[each.key].zone, "none")}, name ${try(local.edge_expected_names[each.key].fqdn, "none")}): run `just edge-render`."
    }
    # a specpulse.ai record only once that zone's settings are LIVE (specpulse-zone.tf, local.specpulse_zone_live):
    # Bot Fight Mode off and exactly the cache, configuration and rate-limiting entrypoints, each holding exactly its
    # reviewed rule, enabled, and nothing else set. Checked against Cloudflare at plan time, so a plan that would
    # create the record together with the settings is refused. Every instance refers to the check, so once the zone
    # has a record, a plan targeted at any record (a chifor.me one too) reads the zone: drift does not fail a
    # chifor.me record's plan, but a read that fails does.
    precondition {
      condition     = try(each.value.zone, local.edge_dns.zone) != "specpulse.ai" || local.specpulse_zone_live
      error_message = "${each.key} is in zone specpulse.ai, whose settings are not live, failing: ${join(", ", local.specpulse_live_failing)} (specpulse-zone.tf, local.specpulse_live_checks: Bot Fight Mode, JS detections, the zone's entrypoints, and each entrypoint's one reviewed rule and its parameters). Apply specpulse-zone.tf on its own first and read it back (docs/runbooks/specpulse-hosted.md, phase 4, steps 2 and 3). A plan that creates this record together with the zone settings is refused."
    }
  }

  # Create the Access apps (access.tf) BEFORE any record they gate, so an Access-gated host is
  # already gated the moment its name resolves through the tunnel.
  depends_on = [
    cloudflare_zero_trust_access_application.dev_worker,
    cloudflare_zero_trust_access_application.k8s_tools,
    cloudflare_zero_trust_access_application.admin_uis,
    cloudflare_zero_trust_access_application.vault_admin, # /admin gated before vault.chifor.me resolves
    cloudflare_zero_trust_access_application.openbao,
    cloudflare_zero_trust_access_application.dsh,
    cloudflare_zero_trust_access_application.pi,
    cloudflare_zero_trust_access_application.nibe,
  ]
}
