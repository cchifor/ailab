#!/usr/bin/env python3
"""Negative tests for the edge record guards of the Cloudflare module (kubernetes/infra/cloudflare/dns.tf), run by
OpenTofu's own evaluator: `tofu test` with a mocked provider, on a COPY of the module whose kubernetes/edge files are
replaced per case. The copy leaves out the module's *-import.tf files, which adopt live objects: the mock cannot
import. No credentials and no Cloudflare API call: the mock answers every read. Needs docker, and network
access for `tofu init` (it downloads the provider the lock file pins). Run from the repo root:

    python3 scripts/tests/cloudflare_dns_guards.py

The hashes in dns-records.json are self-reported, so each forged artifact here recomputes them exactly as render.py
does. A guard that reads only those hashes passes every forged case; the zone and name guard (guard 6) must fail them:
  committed   the registry and artifact as committed: the plan succeeds (the control: the harness can pass);
  renamed     a published key keeps its record but is named as another zone's host (edge-canary -> specpulse.ai,
              zone specpulse.ai): inside a known zone, a valid shape, hashes recomputed;
  moved       a published key is renamed inside its own zone (edge-canary -> other.chifor.me).

The specpulse.ai records may be planned only once that zone's settings are LIVE (dns.tf's last record guard,
specpulse-zone.tf's specpulse_zone_live), read through the provider's data sources, which the mock answers here:
  published-live        both hosts published (the flip, made here if the registry is not flipped yet) and the zone
                        settings live: the plan succeeds;
  published-not-live    the same records, the zone as Cloudflare creates it (no entrypoint, Bot Fight Mode on): the
                        plan and a plan targeted at the record are refused. This is the plan that would create the
                        records together with the zone settings;
  published-no-ratelimit  everything live but the rate-limiting entrypoint: refused.
  published-foreign-entrypoint  everything live, plus a zone entrypoint the module does not declare (custom rules
                        made in the dashboard): refused.
  published-rule-empty / -disabled / -modified / -extra / -cache-on / -bic-on  the three entrypoints present under
                        their names, but one holds no rule, its rule disabled, the rate limit's threshold changed, a
                        second rule, the cache rule caching, or the configuration rule's browser check on: each
                        refused, in the plan and in a plan targeted at the record, the refusal naming exactly the
                        failing checks (local.specpulse_live_checks);
  published-rule-ssl-override / -block-response / -counting-expression / -requests-to-origin  every reviewed value
                        in place, and one parameter or field more that changes what the rule does: an `ssl` override
                        in the configuration rule, a custom response on the rate limit's block, the rate limit
                        counting another expression, or counting only requests that reach the origin. Refused the
                        same way, in both plans, each by its one check;
  published-rule-credential-check / -config-ratelimit  a credential check on the cache rule, a rate limit on the
                        configuration rule: refused;
  published-rule-expression  the rate limit on another path: refused, naming ratelimit_expression;
  published-rule-reformatted  the cache rule's expression with other whitespace: the plan succeeds;
  published-rule-defaults  the unset values a provider may return (the rate limit's optional fields false, 0 or
                        empty, its counting expression the rule's own, a parameter object with no field set): both
                        plans succeed;
  published-not-live-other-record  the zone not live, a plan targeted at a chifor.me record: it succeeds (the
                        drift blocks a plan of the whole module, and any plan of a specpulse.ai record);
  published-read-fails-other-record  the same targeted plan, a read of the zone failing: the plan fails on the
                        read. Each record's guard refers to the zone check, so a targeted plan reads the zone too;
  unpublished-read-fails-other-record  the same failing read, with both hosts unpublished and no specpulse.ai
                        record (the registry before the flip, and after its rollback): nothing is read, and the
                        targeted plan succeeds.
Every zone mock also carries Cloudflare's own rulesets as read on 2026-12-14 (kind "managed", one of them in phase
http_request_firewall_managed): they are not the zone's entrypoints and never count.

And the zone settings as OpenTofu evaluates them (specpulse-zone.tf), asserted on the plan:
  zone-settings         the rate limit on /auth/start is the only rule of its ruleset, enabled, blocking at 5 per
                        10 s for 10 s, per colo and IP; the cache and configuration rules are enabled too;
  ratelimit-disabled    the module with the rate limit's `enabled = false`: the assertion fails.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
MODULE = ROOT / "kubernetes/infra/cloudflare"
EDGE = ROOT / "kubernetes/edge"
# Pinned by digest, so a failure is attributable to the diff (OpenTofu 1.13.11).
TOFU = "ghcr.io/opentofu/opentofu@sha256:5223c0208298aa2af371ed072cb2401b60823c5508e56060d0b89d60c19a691f"

TEST = """
mock_provider "cloudflare" {
%(mock)s}

%(overrides)s

# the direct target's A record, DNS-only: what the gateway's DDNS keeps
override_data {
  target = data.cloudflare_dns_records.apex
  values = {
    result = [{
      type = "A", proxied = false, content = "203.0.113.1", name = "chifor.me", id = "apex", ttl = 60,
      comment = null, comment_modified_on = null, created_on = null, data = null, meta = null, modified_on = null,
      priority = null, private_routing = null, proxiable = true, settings = null, tags = [], tags_modified_on = null
    }]
  }
}

variables {
  cloudflare_account_id = "00000000000000000000000000000000"
  zone_id               = "11111111111111111111111111111111"
  allow_email           = "owner@example.com"
}

%(runs)s"""

# The plan as `just edge-dns-plan` makes it: it evaluates the output, whose guards see every record.
PLAN = """
run "plan" {
  command = plan
%s}
"""
# A plan targeted at one record: the output is pruned, so only the record's own guards stand.
TARGETED = """
run "targeted" {
  command = plan
  plan_options {
    target = [cloudflare_dns_record.edge["%s"]]
  }
%s}
"""


# What Cloudflare answers about specpulse.ai (specpulse-zone.tf's live check): the module's three entrypoints
def ruleset_id(phase):
    return hashlib.md5(phase.encode()).hexdigest()  # the provider requires 32 hex digits


def entrypoint(phase, name, kind="zone"):
    return (f'{{ id = "{ruleset_id(phase)}", kind = "{kind}", phase = "{phase}", name = "{name}", description = "", '
            f'last_updated = "2026-12-14T00:00:00Z", version = "1" }}')


def hcl(v):
    """A Python value as an HCL literal (strings as JSON strings, which HCL reads the same here)."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, list):
        return "[" + ", ".join(hcl(x) for x in v) + "]"
    return "{ " + ", ".join(f"{k} = {hcl(x)}" for k, x in v.items()) + " }"


# The one reviewed rule of each entrypoint, as Cloudflare returns it (every attribute the provider's data source has;
# the parameters the live check does not read are null). Kept equal to specpulse-zone.tf's locals: if they drift,
# published-live fails.
AUTH_PATHS = ('(http.host eq "auth.specpulse.ai") or (http.host eq "specpulse.ai" and (starts_with('
              'http.request.uri.path, "/auth/") or http.request.uri.path in {"/login" "/signup" "/logout" '
              '"/api/v1/commands/logout"}))')


# Every attribute of a rule's action_parameters in the data source (provider 5.30.0, the lock file's): an override
# must give each one, so the mock sets the rule's own parameters and null for the rest.
AP_FIELDS = ["additional_cacheable_ports", "algorithms", "asset_name", "automatic_https_rewrites", "autominify",
             "bic", "browser_ttl", "cache", "cache_key", "cache_reserve", "content", "content_converter",
             "content_type", "cookie_fields", "disable_apps", "disable_rum", "disable_zaraz", "edge_ttl",
             "email_obfuscation", "expression", "fonts", "from_list", "from_value", "headers", "host_header",
             "hotlink_protection", "id", "immutable", "increment", "matched_data", "max_age", "mirage",
             "must_revalidate", "must_understand", "no_cache", "no_store", "no_transform", "operation",
             "opportunistic_encryption", "origin", "origin_cache_control", "origin_error_page_passthru",
             "origin_range_requests", "overrides", "phases", "polish", "private", "products", "proxy_revalidate",
             "public", "raw_response_fields", "read_timeout", "redirects_for_ai_training",
             "request_body_buffering", "request_fields", "respect_strong_etags", "response",
             "response_body_buffering", "response_fields", "rocket_loader", "rules", "ruleset", "rulesets",
             "s_maxage", "security_level", "serve_stale", "server_side_excludes", "sni", "ssl", "stale_if_error",
             "stale_while_revalidate", "status_code", "strip_etags", "strip_last_modified", "strip_set_cookie",
             "sxg", "transformed_request_fields", "uri", "values", "vary", "webmcp_enabled", "webmcp_packs"]


def rule(action, expression, ratelimit=None, enabled=True, rid="0", params=None, credential_check=None):
    return {"action": action, "categories": None, "description": "", "enabled": enabled,
            "action_parameters": None if params is None else {a: params.get(a) for a in AP_FIELDS},
            "exposed_credential_check": credential_check, "expression": expression,
            "id": hashlib.md5(rid.encode()).hexdigest(), "logging": None, "ratelimit": ratelimit, "ref": rid}


def ratelimit(requests=5, period=10, mitigation=10, characteristics=("cf.colo.id", "ip.src"), **fields):
    """The rate limit as Cloudflare returns it; `fields` sets its other fields (unset: null)."""
    return dict({"characteristics": list(characteristics), "counting_expression": None, "mitigation_timeout": mitigation,
                 "period": period, "requests_per_period": requests, "requests_to_origin": None,
                 "score_per_period": None, "score_response_header_name": None}, **fields)


CACHE_PARAMS = {"cache": False}
CONFIG_PARAMS = {"bic": False, "security_level": "essentially_off", "email_obfuscation": False,
                 "automatic_https_rewrites": False, "rocket_loader": False}
RL_EXPR = '(http.request.uri.path eq "/auth/start")'
REVIEWED_RULES = {"cache": [rule("set_cache_settings", AUTH_PATHS, rid="cache", params=CACHE_PARAMS)],
                  "config": [rule("set_config", AUTH_PATHS, rid="config", params=CONFIG_PARAMS)],
                  "ratelimit": [rule("block", RL_EXPR, ratelimit(), rid="rl")]}


# Cloudflare's own rulesets on specpulse.ai, as read on 2026-12-14 (none is an entrypoint of the zone)
MANAGED = [entrypoint("http_request_sanitize", "Cloudflare Normalization Ruleset", "managed"),
           entrypoint("http_response_firewall_custom", "Cloudflare Managed Response Firewall Default", "managed"),
           entrypoint("http_request_firewall_managed", "Cloudflare Managed Free Ruleset", "managed"),
           entrypoint("ddos_l7", "DDoS L7 ruleset", "managed")]


LIVE_ENTRYPOINTS = {"cache": entrypoint("http_request_cache_settings", "specpulse.ai cache settings"),
                    "config": entrypoint("http_config_settings", "specpulse.ai configuration settings"),
                    "ratelimit": entrypoint("http_ratelimit", "specpulse.ai rate limiting")}


def zone_mock(entrypoints=tuple(LIVE_ENTRYPOINTS), fight_mode=False, enable_js=False, extra=(), rules=None) -> dict:
    """The provider's answers: the rulesets list and bot management (mock_data), and each present entrypoint's rules
    (an override per data source instance; `rules` replaces some entrypoints' reviewed rules)."""
    rulesets = ", ".join(MANAGED + [LIVE_ENTRYPOINTS[e] for e in entrypoints] + list(extra))
    rules = dict(REVIEWED_RULES, **(rules or {}))
    overrides = "".join(f'override_data {{\n  target = data.cloudflare_ruleset.specpulse_live["{e}"]\n'
                        f'  values = {{ rules = {hcl(rules[e])} }}\n}}\n' for e in entrypoints)
    return {"mock": f'  mock_data "cloudflare_rulesets" {{\n    defaults = {{ rulesets = [{rulesets}] }}\n  }}\n'
                    f'  mock_data "cloudflare_bot_management" {{\n    defaults = {{ fight_mode = {str(fight_mode).lower()}, '
                    f'enable_js = {str(enable_js).lower()} }}\n  }}\n',
            "overrides": overrides}


LIVE = zone_mock()
# the zone as Cloudflare creates it: no entrypoint, Bot Fight Mode and JS detections on
NOT_LIVE = zone_mock(entrypoints=(), fight_mode=True, enable_js=True)
ZONE_GUARD = "is in zone specpulse.ai, whose settings are not live"
# a read of the zone that fails: the bot management answer is one the provider's type refuses, so reading it is an
# error (the mock's stand-in for a read the token is not allowed, or an API error)
READ_FAILS = dict(LIVE, mock=LIVE["mock"].replace("fight_mode = false", 'fight_mode = "unreadable"'))
READ_ERROR = "Error: Invalid mock/override field `fight_mode`"
READ_FAILED = "with data.cloudflare_bot_management.specpulse_live[0]"

# specpulse-zone.tf's rules as planned (OpenTofu's own evaluation of the module, not its text)
ZONE_SETTINGS = """
run "zone_settings" {
  command = plan
  assert {
    condition     = length(cloudflare_ruleset.specpulse_ratelimit.rules) == 1 && cloudflare_ruleset.specpulse_ratelimit.rules[0].enabled == true
    error_message = "the /auth/start rate limit is not the one enabled rule of its ruleset"
  }
  assert {
    condition = (cloudflare_ruleset.specpulse_ratelimit.rules[0].action == "block"
      && cloudflare_ruleset.specpulse_ratelimit.rules[0].expression == "(http.request.uri.path eq \\"/auth/start\\")"
      && cloudflare_ruleset.specpulse_ratelimit.rules[0].ratelimit.requests_per_period == 5
      && cloudflare_ruleset.specpulse_ratelimit.rules[0].ratelimit.period == 10
      && cloudflare_ruleset.specpulse_ratelimit.rules[0].ratelimit.mitigation_timeout == 10
    && cloudflare_ruleset.specpulse_ratelimit.rules[0].ratelimit.characteristics == tolist(["cf.colo.id", "ip.src"]))
    error_message = "the /auth/start rate limit is not 5 per 10 s per colo and IP, blocking for 10 s"
  }
  assert {
    condition     = cloudflare_ruleset.specpulse_cache.rules[0].enabled == true && cloudflare_ruleset.specpulse_config.rules[0].enabled == true
    error_message = "the cache or the configuration rule is not enabled"
  }
}
"""
RATELIMIT_OFF = "the /auth/start rate limit is not the one enabled rule of its ruleset"


def ratelimit_disabled(zone_tf: str) -> str:
    """specpulse-zone.tf with the rate limit's rule disabled (and nothing else changed)."""
    start = zone_tf.index('resource "cloudflare_ruleset" "specpulse_ratelimit" {')
    at = zone_tf.index("    enabled = true\n", start)
    return zone_tf[:at] + "    enabled = false\n" + zone_tf[at + len("    enabled = true\n"):]


# guard 6's two messages (dns.tf), as tofu wraps them; matched with the whitespace collapsed
ARTIFACT_GUARD = "names a host differently from kubernetes/edge/hostnames.yaml (its zone or its name)"
RECORD_GUARD = ("edge-canary is not named as kubernetes/edge/hostnames.yaml names it (zone chifor.me, name "
                "edge-canary.chifor.me)")


def binding(registry_text: str, records: dict) -> str:
    """render.py's records_binding(), without importing render (no PyYAML needed here)."""
    canon = json.dumps(records, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((registry_text.replace("\r", "") + "\n" + canon).encode("utf-8")).hexdigest()


def forged(doc: dict, registry_text: str, key: str, **fields) -> dict:
    doc = json.loads(json.dumps(doc))
    doc["records"][key].update(fields)
    doc["binding_sha256"] = binding(registry_text, doc["records"])
    return doc


def published(registry_text: str, doc: dict) -> tuple[str, dict]:
    """The registry and artifact with specpulse.ai and auth.specpulse.ai published, as phase 4's flip makes them
    (render.py's record shape and hashes); unchanged if the committed registry is flipped already."""
    if "specpulse-ai" in doc["records"]:
        return registry_text, doc
    # the two hosts are the registry's only `publish: false` ones; the flip sets both true
    lines = [i for i, ln in enumerate(registry_text.split("\n")) if ln == "    publish: false"]
    keys = [ln for ln in registry_text.split("\n") if ln in ("  specpulse-ai:", "  specpulse-ai-auth:")]
    assert len(lines) == 2 and len(keys) == 2, "the published variant assumes the two hosts are the unpublished ones"
    text = registry_text.replace("\n    publish: false\n", "\n    publish: true\n")
    doc = json.loads(json.dumps(doc))
    for hid, fqdn in (("specpulse-ai", "specpulse.ai"), ("specpulse-ai-auth", "auth.specpulse.ai")):
        doc["records"][hid] = {"mode": "tunnel", "type": "CNAME", "content": f"{doc['tunnel_id']}.cfargotunnel.com",
                               "proxied": True, "ttl": 1, "zone": "specpulse.ai", "fqdn": fqdn}
    doc["registry_sha256"] = hashlib.sha256(text.replace("\r", "").encode("utf-8")).hexdigest()
    doc["binding_sha256"] = binding(text, doc["records"])
    return text, doc


def unpublished(registry_text: str, doc: dict) -> tuple[str, dict]:
    """The inverse: both hosts `publish: false` and no specpulse.ai record, as before the flip and after its
    rollback; unchanged if the committed registry is not flipped."""
    if "specpulse-ai" not in doc["records"]:
        return registry_text, doc
    text = registry_text
    for key in ("\n  specpulse-ai:\n", "\n  specpulse-ai-auth:\n"):
        at = text.index("\n    publish: true\n", text.index(key))
        text = text[:at] + "\n    publish: false\n" + text[at + len("\n    publish: true\n"):]
    doc = json.loads(json.dumps(doc))
    for hid in ("specpulse-ai", "specpulse-ai-auth"):
        del doc["records"][hid]
    doc["registry_sha256"] = hashlib.sha256(text.replace("\r", "").encode("utf-8")).hexdigest()
    doc["binding_sha256"] = binding(text, doc["records"])
    return text, doc


def without_output_guard(dns_tf: str) -> str:
    """dns.tf with the OUTPUT's copy of guard 6 removed: what a plan that prunes the output (a `-target` plan, on
    the versions that prune it) leaves standing, so the record's own copy is tested alone."""
    start = dns_tf.index("  precondition {\n    condition = alltrue([for k, r in local.edge_dns.records :")
    end = dns_tf.index("\n  }\n", start) + len("\n  }\n")
    assert dns_tf.index('output "edge_dns_artifact"') < start < dns_tf.index('resource "cloudflare_dns_record" "edge"')
    return dns_tf[:start] + dns_tf[end:]


GUARD_ERRORS = ("Error: Module output value precondition failed", "Error: Resource precondition failed",
                "Error: Test assertion failed")


def run(case: str, artifact: dict, expect: list[str], runs: str, work: pathlib.Path,
        record_guard_only: bool = False, mock: dict | None = None, registry_text: str | None = None,
        zone_tf=None, errors: tuple = GUARD_ERRORS) -> list[str]:
    """`tofu test` of `runs` on a copy of the module with `artifact` as dns-records.json. With `expect`, every run
    must fail, only with `errors` (the guards', by default), and with every one of those messages; without, every
    run must pass."""
    tree = work / case
    mod, edge = tree / "kubernetes/infra/cloudflare", tree / "kubernetes/edge"
    mod.mkdir(parents=True)
    edge.mkdir(parents=True)
    # The module's code only: no tfvars, no state, no .terraform, and no *-import.tf. An import block adopts a live
    # object, and the mocked provider cannot import (OpenTofu panics in its ImportResourceState), so import blocks
    # live in those files and nowhere else.
    for f in sorted(MODULE.glob("*.tf")):
        if f.name.endswith("-import.tf"):
            continue
        assert not any(ln.startswith("import {") for ln in f.read_text(encoding="utf-8").splitlines()), (
            f"{f.name} has an import block: move it to a *-import.tf file")
        shutil.copy(f, mod / f.name)
    if record_guard_only:
        (mod / "dns.tf").write_text(without_output_guard((mod / "dns.tf").read_text(encoding="utf-8")),
                                    encoding="utf-8")
    if zone_tf is not None:
        (mod / "specpulse-zone.tf").write_text(zone_tf((mod / "specpulse-zone.tf").read_text(encoding="utf-8")),
                                               encoding="utf-8")
    lock = MODULE / ".terraform.lock.hcl"
    if lock.exists():
        shutil.copy(lock, mod / ".terraform.lock.hcl")
    if registry_text is None:
        shutil.copy(EDGE / "hostnames.yaml", edge / "hostnames.yaml")
    else:
        (edge / "hostnames.yaml").write_bytes(registry_text.encode("utf-8"))
    (edge / "dns-records.json").write_text(json.dumps(artifact, indent=2) + "\n", encoding="utf-8")
    (mod / "tests").mkdir()
    mock = mock or LIVE
    (mod / "tests" / "guards.tftest.hcl").write_text(TEST % dict(mock, runs=runs), encoding="utf-8")
    env = dict(os.environ, MSYS_NO_PATHCONV="1")
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{tree}:/t", "-w", "/t/kubernetes/infra/cloudflare",
                        "--entrypoint", "sh", TOFU, "-c",
                        "tofu init -backend=false -input=false >/dev/null && tofu test -no-color"],
                       capture_output=True, text=True, env=env)
    out = r.stdout + r.stderr
    n = runs.count("\nrun ")
    if expect:
        # each run fails, every error is one of the expected kinds, and each expected message is among them
        flat = " ".join(out.split())
        found = [ln for ln in out.splitlines() if ln.startswith("Error: ")]
        ok = (r.returncode != 0 and f"0 passed, {n} failed" in out and len(found) >= n
              and all(e in errors for e in found) and all(m in flat for m in expect))
    else:
        ok = r.returncode == 0 and f"{n} passed, 0 failed" in out
    print(f"  {'ok  ' if ok else 'FAIL'} [{case}] {'refused by: ' + '; '.join(expect) if expect else 'every plan succeeds'}")
    if not ok:
        print(out[-3000:])
    return [] if ok else [case]


def main() -> int:
    if shutil.which("docker") is None:
        print("cloudflare_dns_guards: docker is required", file=sys.stderr)
        return 2
    registry_text = (EDGE / "hostnames.yaml").read_bytes().decode("utf-8")
    doc = json.loads((EDGE / "dns-records.json").read_text(encoding="utf-8"))
    assert "edge-canary" in doc["records"], "the cases assume it"
    work = pathlib.Path(tempfile.mkdtemp(prefix="cf-guards-"))
    failures = []
    try:
        failures += run("committed", doc, [], PLAN % "" + TARGETED % ("edge-canary", ""), work)
        for case, fields in (("renamed", {"zone": "specpulse.ai", "fqdn": "specpulse.ai"}),
                             ("moved", {"zone": "chifor.me", "fqdn": "other.chifor.me"})):
            bad = forged(doc, registry_text, "edge-canary", **fields)
            failures += run(f"{case}-plan", bad, [ARTIFACT_GUARD], PLAN % "", work)
            failures += run(f"{case}-record", bad, [RECORD_GUARD], TARGETED % ("edge-canary", ""),
                            work, record_guard_only=True)
        text, pub = published(registry_text, doc)
        both = PLAN % "" + TARGETED % ("specpulse-ai", "")
        failures += run("published-live", pub, [], both, work, registry_text=text)
        failures += run("published-not-live-plan", pub, [ZONE_GUARD], PLAN % "", work, mock=NOT_LIVE,
                        registry_text=text)
        failures += run("published-not-live-record", pub, [ZONE_GUARD, "bot_fight_mode_off", "entrypoints_exact"],
                        TARGETED % ("specpulse-ai", ""), work, mock=NOT_LIVE, registry_text=text)
        # the zone's drift blocks a plan of the whole module, but not one targeted at another zone's record
        failures += run("published-not-live-other-record", pub, [], TARGETED % ("edge-canary", ""), work,
                        mock=NOT_LIVE, registry_text=text)
        # ... but that targeted plan still READS the zone (the record's guard refers to the live check), so a read
        # that fails fails it; with no specpulse.ai record (before the flip, after its rollback) nothing is read
        failures += run("published-read-fails-other-record", pub, [READ_FAILED], TARGETED % ("edge-canary", ""),
                        work, mock=READ_FAILS, registry_text=text, errors=(READ_ERROR,))
        before_text, before = unpublished(registry_text, doc)
        failures += run("unpublished-read-fails-other-record", before, [], TARGETED % ("edge-canary", ""), work,
                        mock=READ_FAILS, registry_text=before_text)
        failures += run("published-no-ratelimit", pub, [ZONE_GUARD, "entrypoints_exact", "ratelimit_one_rule"],
                        PLAN % "", work, mock=zone_mock(entrypoints=("cache", "config")), registry_text=text)
        failures += run("published-foreign-entrypoint", pub, [ZONE_GUARD, "failing: entrypoints_exact ("], PLAN % "",
                        work, mock=zone_mock(extra=[entrypoint("http_request_firewall_custom", "default")]),
                        registry_text=text)
        # the three entrypoints under their names, one of them not holding exactly its reviewed rule, each named
        # by its failing checks (all of them, in order)
        broken = {
            "empty": ({"cache": []}, "cache_action, cache_enabled, cache_expression, cache_one_rule, "
                                     "cache_param_cache, cache_params_reviewed_only ("),
            "disabled": ({"ratelimit": [rule("block", RL_EXPR, ratelimit(), enabled=False, rid="rl")]},
                         "ratelimit_enabled ("),
            "modified": ({"ratelimit": [rule("block", RL_EXPR, ratelimit(50), rid="rl")]},
                         "ratelimit_requests_per_period ("),
            "extra": ({"config": REVIEWED_RULES["config"] + [rule("set_config", "(true)", rid="extra",
                                                                 params=CONFIG_PARAMS)]}, "config_one_rule ("),
            "cache-on": ({"cache": [rule("set_cache_settings", AUTH_PATHS, rid="cache", params={"cache": True})]},
                         "cache_param_cache ("),
            "bic-on": ({"config": [rule("set_config", AUTH_PATHS, rid="config",
                                        params=dict(CONFIG_PARAMS, bic=True))]}, "config_param_bic ("),
            # every reviewed value, and one parameter or field more that changes what the rule does
            "ssl-override": ({"config": [rule("set_config", AUTH_PATHS, rid="config",
                                              params=dict(CONFIG_PARAMS, ssl="flexible"))]},
                             "config_params_reviewed_only ("),
            "block-response": ({"ratelimit": [rule("block", RL_EXPR, ratelimit(), rid="rl", params={"response": {
                "content": "slow down", "content_type": "text/plain", "status_code": 429}})]},
                               "ratelimit_params_reviewed_only ("),
            "counting-expression": ({"ratelimit": [rule("block", RL_EXPR, ratelimit(
                counting_expression='(http.request.uri.path eq "/auth/go")'), rid="rl")]},
                                    "ratelimit_counting_expression ("),
            "requests-to-origin": ({"ratelimit": [rule("block", RL_EXPR, ratelimit(requests_to_origin=True),
                                                       rid="rl")]}, "ratelimit_fields_reviewed_only ("),
        }
        for case, (rules, failing) in broken.items():  # a failed run skips the next, so the two plans run apart
            for kind, runs in (("plan", PLAN % ""), ("record", TARGETED % ("specpulse-ai", ""))):
                failures += run(f"published-rule-{case}-{kind}", pub, [ZONE_GUARD, "failing: " + failing], runs, work,
                                mock=zone_mock(rules=rules), registry_text=text)
        failures += run("published-rule-expression", pub, [ZONE_GUARD, "failing: ratelimit_expression ("], PLAN % "",
                        work, mock=zone_mock(rules={"ratelimit": [rule("block", '(http.request.uri.path eq "/auth/go")',
                                                                       ratelimit(), rid="rl")]}), registry_text=text)
        # Cloudflare may return the expression reformatted: whitespace is not a difference
        failures += run("published-rule-reformatted", pub, [], PLAN % "", work, registry_text=text,
                        mock=zone_mock(rules={"cache": [rule("set_cache_settings", AUTH_PATHS.replace(" or ", "\n  or  "),
                                                             rid="cache", params=CACHE_PARAMS)]}))
        # nor are the unset values a provider may return: the rate limit's optional fields false, 0 or empty, its
        # counting expression the rule's own, and a parameter object with no field set
        failures += run("published-rule-defaults", pub, [], PLAN % "" + TARGETED % ("specpulse-ai", ""), work,
                        registry_text=text, mock=zone_mock(rules={"ratelimit": [rule(
                            "block", RL_EXPR, ratelimit(counting_expression=RL_EXPR.replace(" eq ", "  eq\n "),
                                                        requests_to_origin=False, score_per_period=0,
                                                        score_response_header_name=""), rid="rl",
                            params={"response": {"content": None, "content_type": None, "status_code": None}})]}))
        # a credential check, or a rate limit on another rule, changes what that rule does
        failures += run("published-rule-credential-check", pub, [ZONE_GUARD, "failing: cache_no_credential_check ("],
                        PLAN % "", work, registry_text=text, mock=zone_mock(rules={"cache": [rule(
                            "set_cache_settings", AUTH_PATHS, rid="cache", params=CACHE_PARAMS, credential_check={
                                "password_expression": "url_decode(http.request.body.form[\"password\"][0])",
                                "username_expression": "url_decode(http.request.body.form[\"username\"][0])"})]}))
        failures += run("published-rule-config-ratelimit", pub, [ZONE_GUARD, "failing: config_no_ratelimit ("],
                        PLAN % "", work, registry_text=text, mock=zone_mock(rules={"config": [rule(
                            "set_config", AUTH_PATHS, ratelimit(), rid="config", params=CONFIG_PARAMS)]}))
        failures += run("zone-settings", doc, [], ZONE_SETTINGS, work)
        failures += run("ratelimit-disabled", doc, [RATELIMIT_OFF], ZONE_SETTINGS, work, zone_tf=ratelimit_disabled)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"cloudflare_dns_guards: {'FAILED ' + str(len(failures)) if failures else 'all passed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
