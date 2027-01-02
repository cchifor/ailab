#!/usr/bin/env python3
"""Validate the edge registry and render the edge proxy's Caddyfile from it.

    python3 scripts/edge/render.py            # write the Caddyfile, its site files, dns-records.json and lan-hosts.json
    python3 scripts/edge/render.py --check    # fail if any committed output is stale, or a site file is not rendered (CI)
    python3 scripts/edge/render.py --validate # schema only

The registry (kubernetes/edge/hostnames.yaml) and the standard (docs/standards/edge-ingress.md)
define the semantics; this file is their one implementation. The proxy listens on:

  :8443  direct  TLS; the VIP's :443 (LAN + the gateway's WAN forward). Client = the TCP peer.
  :8444  apps    TLS; the Apps VIP's :443 (LAN only, no forward): the App zones' sites, 1 MiB heads.
                 Client = the TCP peer.
  :8080  tunnel  plain HTTP; only cloudflared reaches it. Client = CF-Connecting-IP.
  :8081  redirect to https, trusted sources only (the VIP's :80).
  :8082  /healthz (503 while /config/drain exists).  :9180 /metrics.

--test-profile FILE renders the same rules with the backends, the auth service and the source
ranges swapped for a docker fixture (scripts/tests/edge_runtime.sh); production never uses it.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import ipaddress
import json
import pathlib
import re
import sys

try:
    import yaml
except ImportError:  # pragma: no cover - the runners and the workstation have PyYAML
    sys.exit("render.py needs PyYAML (python3 -m pip install pyyaml)")

ROOT = pathlib.Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "kubernetes/edge/hostnames.yaml"
OUTPUT = ROOT / "kubernetes/apps/apps/edge/proxy/Caddyfile"
DNS_OUTPUT = ROOT / "kubernetes/edge/dns-records.json"  # consumed by kubernetes/infra/cloudflare/dns.tf
# consumed by the runner roles (ansible/roles/lan_direct_dns): LAN clients that do not use the gateway resolver
LAN_HOSTS_OUTPUT = ROOT / "kubernetes/edge/lan-hosts.json"
# Every registry zone other than the default one has its site (:8443, or :8444 for an App zone) in a file of its own
# beside the Caddyfile, site-<certificate>.caddy (render_sites), read from the ConfigMap at /etc/caddy. The Caddyfile
# imports STAGED_DIR/sites/*.caddy, where cert-reloader.sh writes a one-line pointer to a zone's site file only once
# it has validated that zone's pair ON ITS OWN and staged exactly those bytes at STAGED_DIR/<certificate>.pem. So a
# zone whose pair is missing, stuck or broken is not served, and never stops the default zone's site from loading or
# renewing (ADR 0040, amendment 2026-12-14; docs/standards/edge-ingress.md, section 6).
STAGED_DIR = "/certs-staged"
BASE_NAMES_MARK = "# base-names: "  # the Caddyfile line cert-reloader.sh base_names() reads
SITE_IMPORT = f"import {STAGED_DIR}/sites/*.caddy"

AUTHELIA = "authelia.auth.svc.cluster.local:9091"
PROM_TEXT = "text/plain; version=0.0.4; charset=utf-8"  # Prometheus text exposition format

TOP_KEYS = {"version", "zone", "zones", "direct_target", "edge_default", "force_tunnel", "vip", "apps_vip", "tunnel_id",
            "trusted_sources", "admin_sources", "cluster_sources", "agent_sources", "tunnel_trusted_proxies",
            "hosts"}
HOST_KEYS = {"exposure", "edge", "auth", "authelia_group", "access_gated", "lan_dns", "backend",
             "uri_guard", "routes", "routes_default", "restricted_paths", "smoke", "cluster_access",
             "cluster_dns", "agent_access", "zone", "name", "publish", "unavailable_page"}
REQUIRED_HOST_KEYS = {"exposure", "auth", "access_gated", "lan_dns", "backend", "smoke"}
BACKEND_KEYS = {"url", "respond", "tls_insecure_skip_verify", "tls_ca", "tls_server_name", "host_header",
                "forwarded_port", "no_store", "keep_no_transform", "strip_cookies"}
SMOKE_KEYS = {"status", "status_any", "location_contains", "path"}
ZONE_KEYS = {"cert_dir", "certificate"}
# A host id: the stable key of a host (Caddy matcher names, dns-records.json keys, OpenTofu resource addresses).
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
# A zone, or a host's record name inside its zone ("@" is the zone apex): dot-separated DNS labels.
DNS_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")
# A wildcard record name: `*` as the leftmost label, then DNS labels or nothing (`*.c1` in sandbox.chifor.me is
# *.c1.sandbox.chifor.me). It matches exactly one label in that place, as Caddy's host matcher, a certificate's SAN and
# a resolver's wildcard record do. Only for a private, unpublished host outside the default zone (validate()).
WILDCARD_NAME_RE = re.compile(r"^\*(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")
# The label that stands in for a wildcard's `*` wherever a client must send one concrete name: the LAN smoke and the
# cert-probe (probe_name()). The backend behind a wildcard answers it as any other unknown label.
PROBE_LABEL = "edge-smoke"
# Domains where every host, at the domain or any name under it, strips cookies both ways (backend strip_cookies: also
# the upstream's Clear-Site-Data, which reaches past the App's own name) and stays private and unpublished: the
# Workbricks apps domain, where no cookie may reach a server (Workbricks decision 0012; sandbox-router strips them too,
# the edge repeats the rule). Matched on the resolved name, not the zone, so a zone nested deeper
# (c2.sandbox.chifor.me) cannot step around it. Never published, private only: these Apps share
# chifor.me's registrable domain with the admin services, where browser script on an App page could read and set
# chifor.me cookies. The owner accepted that for the LAN only (Workbricks decision 0073, the standard's accepted
# risks); this refusal is its guard until a dedicated registrable domain with its public-suffix entry exists.
COOKIELESS_DOMAINS = {"sandbox.chifor.me"}
# The policy of every answer on an App host (a host at or under COOKIELESS_DOMAINS, app_host()) that has none of its
# own, the edge's own answers included. Workbricks rule 12: worker-src resolves to 'none' on every answer there, or App
# script could register a root-scoped service worker from a policy-less document of its origin through a sibling frame.
APP_POLICY = "default-src 'none'"
# The second policy field of every answer there, whatever policy it has: a browser enforces every field, so this
# holds worker-src at 'none' under an upstream policy that would allow workers, and never loosens one.
WORKER_POLICY = "worker-src 'none'"
# The TLS listeners. DIRECT_PORT is the VIP's :443 (the LAN and the gateway's WAN forward): every zone's site but the
# Apps', 64 KB request heads, which Authelia's buffers are sized to. APPS_PORT is the Apps VIP's :443 (`apps_vip`, LAN
# only: no forward targets it, and the NetworkPolicy admits the LAN tier alone): the site of every zone at or under the
# apps domain, and nothing else, with request heads up to 1 MiB, so one App's cookies cannot make another fail with 431
# (Workbricks decision 0012). Go's own 431 past that still has no policy (an open exception to rule 12, at the apps
# server below). Its hosts never ask Authelia (scripts/tests/test_authelia_server_buffers.py). ADR 0040, amendment
# 2026-12-26.
DIRECT_PORT, APPS_PORT = 8443, 8444
# A smoke path: an origin-form target with no spaces or quotes.
SMOKE_PATH_RE = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*$")
# Names whose edge is the tunnel and nothing else (plans/2026-12-14-specpulse-hosted-signin.md, D7): their only
# rate limit is Cloudflare's, so `edge: direct`, `edge: default` (a later `edge_default: direct` would serve the WAN)
# and `exposure: private` are refused. Keyed by FQDN, so a renamed id cannot step around it.
SPEC_PULSE_IDENTITY = "auth.specpulse.ai"
TUNNEL_ONLY = {"specpulse.ai", SPEC_PULSE_IDENTITY}
# Values interpolated into the Caddyfile: no whitespace, quotes, braces or backticks.
SAFE_TOKEN = re.compile(r"^[A-Za-z0-9._:/-]+$")
# A fixed response body: words, '=', and the {remote_host} placeholder only.
SAFE_RESPOND = re.compile(r"^[A-Za-z0-9 =._:-]*(\{remote_host\}[A-Za-z0-9 =._:-]*)?$")

# Refused on hosts with uri_guard, matched on the RAW request target before the query string:
# dot segments, ';' and percent-encoded dots, slashes, backslashes, semicolons and percents (double
# encoding), any case. Caddy matches paths after decoding, the backends may normalise differently;
# refusing the ambiguous forms outright removes the question (id: Keycloak realms, vault: /admin).
URI_GUARD = r"(?i)^[^?]*(\.\.|/\./|/\.$|;|%2e|%2f|%5c|%25|%3b|\\)"
# The tunnel listener's client address comes from CF-Connecting-IP. Caddy parses that header itself
# (client_ip_headers) and falls back to the TCP peer when it is missing or not a valid address, so
# "the client IP equals the peer" is exactly "no valid CF-Connecting-IP" (a visitor can never BE the
# cloudflared pod, so refusing that one address is no loss). Caddy's parser also strips a port or a
# zone, so the raw value must first have the bare shape of one address: a dotted quad, or IPv6
# characters with at least two colons; no port, zone, brackets or list. A comma anywhere in the joined
# header value (several values, or several header lines) is refused separately.
CF_IP_SHAPE = r"^(([0-9]{1,3}\.){3}[0-9]{1,3}|[0-9A-Fa-f]*:[0-9A-Fa-f]*:[0-9A-Fa-f:.]*)$"

# Removed from every request before routing, on both listeners: identity and forwarding headers
# only this proxy may set. The direct listener also drops every Cf-* header (no Cloudflare there).
STRIP_ALWAYS = ["Forwarded", "X-Forwarded-*", "X-Real-Ip", "True-Client-Ip", "Cdn-Loop", "Remote-*"]
STRIP_DIRECT = ["Cf-*"]
# Never logged even though Caddy's default redaction (Authorization, Cookie) does not cover them.
LOG_REDACT = ["Cf-Access-Jwt-Assertion", "Cf-Access-Client-Id", "Cf-Access-Client-Secret",
              "Cf-Access-Authenticated-User-Email", "X-Api-Key"]
# Also never logged: what carries sign-in data. A Referer is the previous page's full URL and a Location the next
# one, query included (an OAuth code and state, a Keycloak action token); `request>uri` has its query redacted, these
# are other fields. Cookie and Set-Cookie are redacted by Caddy unless log_credentials is set; deleted here as well.
LOG_DELETE = ["request>headers>Referer", "request>headers>Cookie", "resp_headers>Location", "resp_headers>Set-Cookie"]
# How `request>uri` is written, rule after rule (one multi_regexp filter: Caddy takes one filter per field).
# 1. The share path segment is not logged: a path with a `share` segment and, anywhere after it, a run of at least 48
#    characters of the link alphabet (the nibe host's /share/<link> route, hostnames.yaml; the app's minimum length)
#    is written /share/REDACTED from the segment on, the rest of the uri included: in any letter case, plain or
#    percent-encoded to any depth, in origin or absolute form. It reads the field, not the host, so it holds on every
#    host; a path with no such run stays as it is, nibe's own /api/settings/share/(link|revoke|download) among them.
#    The cost on other hosts: a path with a `share` segment and a link-length run after it (a long file name under a
#    /share/ folder) loses its tail in the log.
# 1b. Past what rule 1 reads (an encoding nested with the hex digits encoded as well, /%25%37%33hare/): a path that
#    holds an encoded percent sign (%25) and a run of at least 48 link characters is written /REDACTED. Nesting needs
#    a %25 (a bare % not followed by two hex digits is refused before anything is logged), so no encoding of a share
#    link gets past the two; paths with a %25 and a long run are rare on any host.
# 2. The query string is written ?REDACTED.
# RE2 matches each in linear time.
LOG_URI_REWRITES = [
    (r"(?i)(/|%(25)*2f)(s|%(25)*[57]3)(h|%(25)*[46]8)(a|%(25)*[46]1)(r|%(25)*[57]2)(e|%(25)*[46]5)(/|%(25)*2f)"
     r"[^?]*[a-z0-9_.%-]{48}.*$", "/share/REDACTED"),
    (r"(?i)^(?:[^?]*%25[^?]*[a-z0-9_.%-]{48}|[^?]*[a-z0-9_.%-]{48}[^?]*%25)[^?]*", "/REDACTED"),
    (r"\?.*$", "?REDACTED"),
]
# A route's request-body cap (hosts.<name>.routes[].max_body), in Caddy's binary units, the whole string (fullmatch:
# no trailing newline); at most 1024MiB, since a cap above that is in effect none.
ROUTE_MAX_BODY = r"([1-9][0-9]{0,6})(KiB|MiB)"
ROUTE_MAX_BODY_CEILING = 1024 * 1024 * 1024


def route_max_body_bytes(value):
    """The cap in bytes, or None when `value` is not one validate accepts."""
    m = re.fullmatch(ROUTE_MAX_BODY, value) if isinstance(value, str) else None
    size = m and int(m.group(1)) * (1024 if m.group(2) == "KiB" else 1024 * 1024)
    return size if m and size <= ROUTE_MAX_BODY_CEILING else None


def _log_uri_filter(w) -> None:
    """The `request>uri` field filter of the access and default loggers (LOG_URI_REWRITES, in order)."""
    w("\t\t\t\trequest>uri multi_regexp {")
    for pattern, replacement in LOG_URI_REWRITES:
        w(f"\t\t\t\t\tregexp `{pattern}` `{replacement}`")
    w("\t\t\t\t}")


class RegistryError(Exception):
    pass


class _UniqueKeyLoader(yaml.SafeLoader):
    """safe_load, except a key repeated in one mapping is an error instead of last-one-wins: a
    second `router:` entry or a second `exposure:` must never silently replace the first."""


def _construct_unique_mapping(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise RegistryError(f"duplicate key {key!r} (line {key_node.start_mark.line + 1})")
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def load_yaml(path):
    with open(path, encoding="utf-8") as f:
        return load_yaml_text(f.read())


def load_yaml_text(text: str):
    return yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass


# --------------------------------------------------------------------------------------------
# validation


# Networks that are never an admin source: no admin_sources.include or admin_sources.networks entry overlaps
# one, and the rendered admin tier reaches none. Guests on the Lab VLAN are not admin sources (C1, 2026-12-29;
# docs/network-plan.md, the Lab table).
NEVER_ADMIN = {"192.168.3.0/24": "the Lab VLAN 3, the untrusted guests"}


def _cidr(value, where, errors):
    try:
        return ipaddress.ip_network(value, strict=True)
    except (ValueError, TypeError):
        errors.append(f"{where}: {value!r} is not a CIDR")
        return None


def validate(reg: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(reg, dict):
        return ["registry: not a mapping"]
    for key in sorted(set(reg) - TOP_KEYS):
        errors.append(f"registry: unknown key {key!r}")
    for key in sorted(TOP_KEYS - set(reg)):
        errors.append(f"registry: missing key {key!r}")
    if errors:
        return errors
    if reg["version"] != 1:
        errors.append("registry: version must be 1")
    zones = reg["zones"]
    if not isinstance(zones, dict) or not zones:
        errors.append("zones: a non-empty mapping of zone -> {cert_dir}")
        zones = {}
    cert_dirs, certificates = [], []
    for zone, z in zones.items():
        where = f"zones.{zone}"
        if not isinstance(zone, str) or not DNS_NAME_RE.match(zone) or "." not in zone:
            errors.append(f"{where}: not a DNS zone name")
            continue
        # A zone may nest inside another (sandbox.chifor.me in chifor.me): every name then belongs to its most
        # specific zone, which the host checks below enforce, so a name has one zone, one site and one certificate.
        if not isinstance(z, dict) or set(z) != ZONE_KEYS:
            errors.append(f"{where}: exactly {{cert_dir, certificate}}")
            continue
        if not (isinstance(z["cert_dir"], str) and SAFE_TOKEN.match(z["cert_dir"]) and z["cert_dir"].startswith("/")):
            errors.append(f"{where}.cert_dir: an absolute path, plain characters only")
        if not (isinstance(z["certificate"], str) and NAME_RE.match(z["certificate"])):
            errors.append(f"{where}.certificate: the name of a cert-manager Certificate in namespace edge")
        cert_dirs.append(z["cert_dir"])
        certificates.append(z["certificate"])
    if len(set(cert_dirs)) != len(cert_dirs):
        errors.append("zones: two zones name the same cert_dir")
    if len(set(certificates)) != len(certificates):
        errors.append("zones: two zones name the same certificate")
    if not isinstance(reg["zone"], str) or reg["zone"] not in zones:
        errors.append(f"zone: the default zone {reg['zone']!r} is not in zones")
    # The direct-mode CNAME target is the name the gateway's DDNS keeps on the WAN address, whatever the host's own
    # zone: a direct host at a zone apex would otherwise be a CNAME to itself.
    if not isinstance(reg["direct_target"], str) or reg["direct_target"] not in zones:
        errors.append(f"direct_target: {reg['direct_target']!r} must be the apex of a zone in zones (its A record is "
                      "the DDNS one)")
    if reg["edge_default"] not in ("direct", "tunnel"):
        errors.append("edge_default: must be direct or tunnel")
    if not isinstance(reg["force_tunnel"], bool):
        errors.append("force_tunnel: must be a bool")
    try:
        vip = ipaddress.ip_address(reg["vip"])
    except ValueError:
        errors.append(f"vip: {reg['vip']!r} is not an address")
        vip = None
    # the Apps VIP: the App hosts' address on the LAN, never the WAN forward's target (scripts/edge/gateway.py)
    try:
        apps_vip = ipaddress.ip_address(reg["apps_vip"])
        if apps_vip.version != 4:
            errors.append(f"apps_vip: an IPv4 address on the LAN, not {apps_vip}")
        elif vip and apps_vip == vip:
            errors.append("apps_vip: must not be the vip (the WAN forward's target; the Apps are LAN only)")
    except ValueError:
        errors.append(f"apps_vip: {reg['apps_vip']!r} is not an address")
    ts = reg["trusted_sources"] or {}
    if set(ts) != {"allow", "exclude"}:
        errors.append("trusted_sources: needs exactly allow and exclude")
    allow = [_cidr(c, "trusted_sources.allow", errors) for c in ts.get("allow") or []]
    for c in ts.get("exclude") or []:
        _cidr(c, "trusted_sources.exclude", errors)
    if not allow:
        errors.append("trusted_sources.allow: empty")
    if vip and any(n and vip in n for n in [ipaddress.ip_network(c) for c in ts.get("exclude") or []
                                             if _ok_cidr(c)]):
        errors.append("vip: must not be an excluded source")
    adm = reg["admin_sources"] or {}
    if set(adm) != {"exclude", "include", "networks"}:
        errors.append("admin_sources: needs exactly exclude, include and networks")
    for c in (adm.get("exclude") or []) + (adm.get("include") or []):
        _cidr(c, "admin_sources", errors)
    networks = adm.get("networks") or []
    for c in networks:
        if _cidr(c, "admin_sources.networks", errors) and c not in (ts.get("allow") or []):
            errors.append(f"admin_sources.networks: {c} is not an entry of trusted_sources.allow")
    if len(set(networks)) != len(networks):
        errors.append("admin_sources.networks: a network is listed twice")
    never = [(ipaddress.ip_network(c), why) for c, why in NEVER_ADMIN.items()]
    for key in ("include", "networks"):
        for c in adm.get(key) or []:
            if _ok_cidr(c):
                for n, why in never:
                    if ipaddress.ip_network(c).overlaps(n):
                        errors.append(f"admin_sources.{key}: {c} overlaps {n} ({why}), which is never an admin source")
    if not errors:
        lan, admin = source_tiers(reg)
        if not admin:
            errors.append("admin_sources: the admin tier is empty")
        # The rendered admin tier reaches no NEVER_ADMIN network.
        for n, why in never:
            if reached := [str(a) for a in admin if a.overlaps(n)]:
                errors.append(f"admin_sources: the admin tier reaches {n} ({why}): {', '.join(reached)}")
        for c in adm.get("include") or []:
            if not any(ipaddress.ip_network(c).subnet_of(n) for n in lan):
                errors.append(f"admin_sources.include: {c} is not inside the LAN tier")
        # A trusted_sources.allow entry that is not in admin_sources.networks is wholly out of the admin tier, an
        # address named in admin_sources.include aside (C1, 2026-12-29).
        before_include = _subtract(lan, [ipaddress.ip_network(c) for c in adm["exclude"]])
        for c in ts["allow"]:
            if c in networks:
                continue
            net = ipaddress.ip_network(c)
            overlap = sorted(n if net.supernet_of(n) else net for n in before_include if n.overlaps(net))
            if overlap:
                errors.append(f"trusted_sources.allow: {c} reaches the admin tier ({', '.join(map(str, overlap))}): "
                              "add it "
                              "to admin_sources.exclude, or list it in admin_sources.networks if people's devices sit "
                              "there")
    cs = reg["cluster_sources"]
    if not isinstance(cs, list) or not cs:
        errors.append("cluster_sources: a non-empty list of CIDRs")
        cs = []
    cluster_nets = [n for n in (_cidr(c, "cluster_sources", errors) for c in cs) if n]
    if not errors:
        lan, _admin = source_tiers(reg)
        allow_nets = [n for n in allow if n]
        for cn in cluster_nets:
            if any(cn.overlaps(n) for n in lan + allow_nets):
                errors.append(f"cluster_sources: {cn} overlaps the LAN tier (the tiers must be disjoint)")
    for c in reg["tunnel_trusted_proxies"] or []:
        _cidr(c, "tunnel_trusted_proxies", errors)
    if not reg["tunnel_trusted_proxies"]:
        errors.append("tunnel_trusted_proxies: empty")
    # The agent tier: the addresses Relay agent VMs arrive from, which are the SNAT addresses of the Proxmox hosts
    # (relay VM provider plan A5, "Edge trust under SNAT"). Single IPv4 addresses, never networks. Each must be
    # OUTSIDE the LAN tier, so listing one here without also excluding it from trusted_sources is refused: inside
    # the LAN tier it would reach every tunnel-mode host, which is the thing this tier exists to prevent.
    ag = reg["agent_sources"]
    if not isinstance(ag, list):
        errors.append("agent_sources: a list of /32 addresses (empty when no host has agent_access)")
        ag = []
    agent_nets = [n for n in (_cidr(c, "agent_sources", errors) for c in ag) if n]
    for n in agent_nets:
        if n.version != 4 or n.prefixlen != 32:
            errors.append(f"agent_sources: {n} is not a single IPv4 address (/32): the tier lists SNAT addresses, "
                          "never a network")
    if len(set(agent_nets)) != len(agent_nets):
        errors.append("agent_sources: an address is listed twice")
    if not errors:
        lan, _admin = source_tiers(reg)
        for an in agent_nets:
            if any(an.overlaps(n) for n in lan):
                errors.append(f"agent_sources: {an} is inside the LAN tier; add it to trusted_sources.exclude (an "
                              "agent source in the LAN tier reaches every tunnel-mode host)")
            if any(an.overlaps(n) for n in cluster_nets):
                errors.append(f"agent_sources: {an} overlaps cluster_sources (the tiers must be disjoint)")
            if any(an.overlaps(ipaddress.ip_network(c)) for c in reg["tunnel_trusted_proxies"]):
                errors.append(f"agent_sources: {an} overlaps tunnel_trusted_proxies")
            if vip and vip in an:
                errors.append(f"agent_sources: {an} is the vip")

    hosts = reg["hosts"]
    if not isinstance(hosts, dict) or not hosts:
        return errors + ["hosts: empty or not a mapping"]
    seen_fqdns: dict[str, str] = {}
    wildcards: dict[str, str] = {}  # a wildcard host's name -> its id
    for name, h in hosts.items():
        where = f"hosts.{name}"
        if not isinstance(name, str) or not NAME_RE.match(name):
            errors.append(f"{where}: invalid DNS label")
            continue
        if not isinstance(h, dict):
            errors.append(f"{where}: not a mapping")
            continue
        for key in sorted(set(h) - HOST_KEYS):
            errors.append(f"{where}: unknown key {key!r}")
        for key in sorted(REQUIRED_HOST_KEYS - set(h)):
            errors.append(f"{where}: missing {key!r}")
        if REQUIRED_HOST_KEYS - set(h):
            continue
        if h["exposure"] not in ("public", "private"):
            errors.append(f"{where}.exposure: public or private")
        if h["exposure"] == "public" and h.get("edge") not in ("default", "direct", "tunnel"):
            errors.append(f"{where}.edge: default, direct or tunnel (required for public hosts)")
        if h["exposure"] == "private" and "edge" in h:
            errors.append(f"{where}.edge: private hosts are never in the tunnel; drop edge")
        host_fqdn = None
        zone_ok = "zone" not in h or (isinstance(h["zone"], str) and h["zone"] in zones)
        wildcard = isinstance(h.get("name"), str) and bool(WILDCARD_NAME_RE.match(h["name"]))
        name_ok = "name" not in h or h["name"] == "@" or wildcard or (isinstance(h["name"], str)
                                                                    and DNS_NAME_RE.match(h["name"]))
        if not zone_ok:
            errors.append(f"{where}.zone: {h['zone']!r} is not in zones")
        if not name_ok:
            errors.append(f"{where}.name: @ (the zone apex) or dot-separated DNS labels (a leftmost * for a wildcard)")
        if zone_ok and name_ok:
            host_fqdn, host_zone = fqdn(reg, name), zone_of(reg, name)
            if host_fqdn in seen_fqdns:
                errors.append(f"{where}: {host_fqdn} is also hosts.{seen_fqdns[host_fqdn]} (one host per name)")
            seen_fqdns.setdefault(host_fqdn, name)
            # every name belongs to its most specific registry zone: one site, one certificate
            inner = [z for z in zones if isinstance(z, str) and z != host_zone and z.endswith("." + host_zone)
                     and (host_fqdn == z or host_fqdn.endswith("." + z))]
            if inner:
                errors.append(f"{where}: {host_fqdn} is inside zone {max(inner, key=len)}, a more specific registry "
                              "zone: give the host that zone")
            for domain in sorted(d for d in COOKIELESS_DOMAINS if host_fqdn == d or host_fqdn.endswith("." + d)):
                if not (isinstance(h["backend"], dict) and h["backend"].get("strip_cookies") is True):
                    errors.append(f"{where}: {host_fqdn} is under {domain}, so it needs backend strip_cookies: true "
                                  "(no cookie reaches a server on the Workbricks apps domain, decision 0012)")
                if h["exposure"] != "private" or h.get("publish") is not False:
                    errors.append(f"{where}: {host_fqdn} is under {domain}, so it must be private with publish: false "
                                  "(the Apps share chifor.me's registrable domain until they have one of their own)")
                # the edge's own answers on an App host follow from its site (APP_POLICY on the error route, for every
                # status): a site of App hosts only, never the catch-all or another zone's
                if not (host_zone == domain or host_zone.endswith("." + domain)):
                    errors.append(f"{where}: {host_fqdn} is under {domain}, so its zone must be too (a site of App "
                                  "hosts only, whose own answers carry APP_POLICY)")
                if "unavailable_page" in h:
                    errors.append(f"{where}: {host_fqdn} is under {domain}, so it has no unavailable_page (its site's "
                                  "error route answers every status with APP_POLICY)")
            if wildcard:
                wildcards[host_fqdn] = name
                # A wildcard serves every label in its place, so only the narrowest shape is allowed: the admin tier
                # on the direct listener (never the tunnel), no public record (a published wildcard would resolve
                # every name under it on the internet), outside the default zone (its site is the catch-all, and its
                # base pair, *.chifor.me, cannot cover a wildcard below it, so the reloader would refuse every
                # renewal), and never shadowing another host (checked after this loop).
                if h["exposure"] != "private":
                    errors.append(f"{where}: a wildcard name is only for a private host")
                if h.get("publish") is not False:
                    errors.append(f"{where}: a wildcard host needs publish: false (no Cloudflare record)")
                if host_zone == reg["zone"]:
                    errors.append(f"{where}: a wildcard host may not be in the default zone {reg['zone']} (its site is "
                                  "the catch-all, and its base pair cannot cover a wildcard below it)")
            if host_fqdn == reg["direct_target"]:
                errors.append(f"{where}: {host_fqdn} is the direct_target, whose A record the gateway's DDNS owns")
            if host_fqdn in TUNNEL_ONLY and (h["exposure"] != "public" or h.get("edge") != "tunnel"):
                errors.append(f"{where}: {host_fqdn} is tunnel-only (exposure public, edge: tunnel): its only "
                              "rate limit is Cloudflare's")
        if "publish" in h and not isinstance(h["publish"], bool):
            errors.append(f"{where}.publish: must be a bool")
        # publish: false is a staging state: no Cloudflare record and no tunnel route, so the host is reachable on the
        # direct listener from its source tiers only. It must stay pinned to the tunnel: on `edge: direct`, or on
        # `edge: default` once edge_default is direct, the direct listener would serve it to every source (the WAN).
        if h.get("publish") is False and h["exposure"] == "public" and h.get("edge") != "tunnel":
            errors.append(f"{where}: publish: false needs edge: tunnel (on direct or default the direct listener "
                          "would serve the WAN)")
        if h["auth"] not in ("native", "authelia", "none"):
            errors.append(f"{where}.auth: native, authelia or none")
        if h["auth"] == "authelia" and not h.get("authelia_group"):
            errors.append(f"{where}: auth authelia needs authelia_group")
        if h["auth"] != "authelia" and "authelia_group" in h:
            errors.append(f"{where}: authelia_group without auth authelia")
        if not isinstance(h["access_gated"], bool) or not isinstance(h["lan_dns"], bool):
            errors.append(f"{where}: access_gated and lan_dns must be bools")
        if h["exposure"] == "private" and h["access_gated"]:
            errors.append(f"{where}: a private host is not access_gated")
        if (h["exposure"] == "public" and h["access_gated"] and h["auth"] != "authelia"
                and effective_mode(reg, name) == "direct"):
            errors.append(f"{where}: access_gated host cannot be direct without auth authelia "
                          "(Cloudflare Access is its only per-person gate)")
        if "unavailable_page" in h:
            if (h["unavailable_page"] != "specpulse" or h["auth"] != "native" or h["access_gated"]
                    or h.get("restricted_paths") or not isinstance(h["backend"], dict) or not h["backend"].get("url")):
                errors.append(f"{where}.unavailable_page requires specpulse, native auth, no gate or restrictions and url")
        if "cluster_access" in h:
            if not isinstance(h["cluster_access"], bool):
                errors.append(f"{where}.cluster_access: must be a bool")
            elif h["cluster_access"]:
                if h["access_gated"]:
                    errors.append(f"{where}: cluster_access is refused on an access_gated host")
                if h["exposure"] == "private" or h.get("restricted_paths"):
                    errors.append(f"{where}: cluster_access is refused on an admin-tier host "
                                  "(private, or with restricted_paths)")
                if h["auth"] != "native":
                    errors.append(f"{where}: cluster_access needs auth native (the host authenticates every request)")
                # Not refused in a non-tunnel mode: the registry must stay valid when edge_default flips to
                # direct (the runbook's emergency switch, rehearsed by scripts/tests/edge_runtime.py). There a
                # direct host admits every source, so cluster_access is simply inert, never wider.
                if h["lan_dns"] is not True:
                    errors.append(f"{where}: cluster_access needs lan_dns: true (the cluster tier is a subset of the lan_dns hosts)")
        # cluster_dns pins the name to the VIP for EVERY pod (lan-hosts.json cluster_hosts, which the Talos node host
        # entries read). Admission (cluster_access) and pinning are separate: a host can admit the cluster tier while
        # only the pods that alias it (hostAliases) resolve it to the VIP (ADR 0040, amendment 2026-12-14).
        if "cluster_dns" in h:
            if not isinstance(h["cluster_dns"], bool):
                errors.append(f"{where}.cluster_dns: must be a bool")
            elif h["cluster_dns"] and h.get("cluster_access") is not True:
                errors.append(f"{where}: cluster_dns needs cluster_access: true (pods pinned to the VIP would get 403)")
        # agent_access admits the agent tier (agent_sources) besides the LAN, on the direct listener only. The same
        # refusals as cluster_access, for the same reason (the host must authenticate every request itself), plus
        # publish: false: a staged host is not ready for a caller that runs arbitrary code.
        if "agent_access" in h:
            if not isinstance(h["agent_access"], bool):
                errors.append(f"{where}.agent_access: must be a bool")
            elif h["agent_access"]:
                if h["access_gated"]:
                    errors.append(f"{where}: agent_access is refused on an access_gated host")
                if h["exposure"] == "private" or h.get("restricted_paths"):
                    errors.append(f"{where}: agent_access is refused on an admin-tier host "
                                  "(private, or with restricted_paths)")
                if h["auth"] != "native":
                    errors.append(f"{where}: agent_access needs auth native (the host authenticates every request)")
                if h.get("publish") is False:
                    errors.append(f"{where}: agent_access is refused on a publish: false host")
                if h["lan_dns"] is not True:
                    errors.append(f"{where}: agent_access needs lan_dns: true (an agent VM resolves the name to the "
                                  "vip through its VNet gateway, which asks the LAN resolver)")
                if not agent_nets:
                    errors.append(f"{where}: agent_access with an empty agent_sources")
        b = h["backend"]
        if not isinstance(b, dict):
            errors.append(f"{where}.backend: not a mapping")
        else:
            for key in sorted(set(b) - BACKEND_KEYS):
                errors.append(f"{where}.backend: unknown key {key!r}")
            if ("url" in b) == ("respond" in b):
                errors.append(f"{where}.backend: exactly one of url or respond")
            if "url" in b and not re.match(r"^https?://[A-Za-z0-9.-]+(:[0-9]+)?$", str(b["url"])):
                errors.append(f"{where}.backend.url: scheme://host[:port] only, got {b['url']!r}")
            if "respond" in b and h["auth"] != "none":
                errors.append(f"{where}: a fixed respond backend must be auth none")
            if "respond" in b and not SAFE_RESPOND.match(str(b["respond"])):
                errors.append(f"{where}.backend.respond: words, '=' and {{remote_host}} only")
            if "tls_insecure_skip_verify" in b and not isinstance(b["tls_insecure_skip_verify"], bool):
                errors.append(f"{where}.backend.tls_insecure_skip_verify: must be a bool, not {b['tls_insecure_skip_verify']!r}")
            if "forwarded_port" in b and not isinstance(b["forwarded_port"], bool):
                errors.append(f"{where}.backend.forwarded_port: must be a bool, not {b['forwarded_port']!r}")
            if b.get("forwarded_port") and "respond" in b:
                errors.append(f"{where}.backend.forwarded_port: needs an upstream url")
            if "no_store" in b and not isinstance(b["no_store"], bool):
                errors.append(f"{where}.backend.no_store: must be a bool, not {b['no_store']!r}")
            if "keep_no_transform" in b and not isinstance(b["keep_no_transform"], bool):
                errors.append(f"{where}.backend.keep_no_transform: must be a bool, not {b['keep_no_transform']!r}")
            if b.get("keep_no_transform") and not b.get("no_store"):
                errors.append(f"{where}.backend.keep_no_transform: needs no_store")
            if "strip_cookies" in b and not isinstance(b["strip_cookies"], bool):
                errors.append(f"{where}.backend.strip_cookies: must be a bool, not {b['strip_cookies']!r}")
            if b.get("strip_cookies") and "respond" in b:
                errors.append(f"{where}.backend.strip_cookies: needs an upstream url")
            for k in ("tls_ca", "tls_server_name", "host_header"):
                if k in b and not (isinstance(b[k], str) and SAFE_TOKEN.match(b[k])):
                    errors.append(f"{where}.backend.{k}: {b[k]!r} is not a plain token")
            if any(k.startswith("tls_") for k in b) and not str(b.get("url", "")).startswith("https://"):
                errors.append(f"{where}.backend: tls_* options need an https url")
        if h["auth"] == "none" and h["exposure"] == "private" and not (isinstance(b, dict) and "respond" in b):
            errors.append(f"{where}: auth none on a private host is only for a fixed respond backend")
        if h["auth"] == "none" and h["access_gated"]:
            errors.append(f"{where}: an access_gated host needs authelia or native auth: in tunnel mode the "
                          "direct listener serves it to every trusted source with no Access in front")
        routes = h.get("routes")
        if routes is not None:
            if not isinstance(routes, list) or not routes:
                errors.append(f"{where}.routes: non-empty list")
            else:
                for i, r in enumerate(routes):
                    if set(r) - {"max_body"} != {"match", "to"} or set(r["match"]) != {"path_regexp"}:
                        errors.append(f"{where}.routes[{i}]: {{match: {{path_regexp}}, to[, max_body]}}")
                        continue
                    _regex(r["match"]["path_regexp"], f"{where}.routes[{i}]", errors)
                    # max_body: a request-body cap on this route alone (Caddy request_body max_size), for one the app
                    # proxies; no route has one otherwise
                    if "max_body" in r and (r["to"] == "404" or route_max_body_bytes(r["max_body"]) is None):
                        errors.append(f"{where}.routes[{i}].max_body: <n>KiB or <n>MiB, at most 1024MiB, on a proxied route")
                    # "404" answers at the edge (an explicit refusal, e.g. a health endpoint); the string, not 404
                    if r["to"] not in ("default", "404") and not (
                            isinstance(r["to"], str) and re.match(r"^https?://[A-Za-z0-9.-]+(:[0-9]+)?$", r["to"])):
                        errors.append(f"{where}.routes[{i}].to: default, \"404\" or scheme://host[:port]")
            if h.get("routes_default") not in ("backend", "404"):
                errors.append(f"{where}.routes_default: backend or 404")
        elif "routes_default" in h:
            errors.append(f"{where}: routes_default without routes")
        for i, rp in enumerate(h.get("restricted_paths") or []):
            if set(rp) != {"path_regexp", "exposure"} or rp["exposure"] not in ("access_gated", "private"):
                errors.append(f"{where}.restricted_paths[{i}]: {{path_regexp, exposure: access_gated|private}}")
                continue
            _regex(rp["path_regexp"], f"{where}.restricted_paths[{i}]", errors)
        if "uri_guard" in h and not isinstance(h["uri_guard"], bool):
            errors.append(f"{where}.uri_guard: bool")
        # One expected outcome, or a list of them; each for `path` (default /).
        checks = h["smoke"] if isinstance(h["smoke"], list) else [h["smoke"]]
        paths = []
        if not checks:
            errors.append(f"{where}.smoke: an empty list")
        for s in checks:
            if not isinstance(s, dict) or set(s) - SMOKE_KEYS or ("status" in s) == ("status_any" in s):
                errors.append(f"{where}.smoke: status or status_any, optional location_contains and path")
            elif "status" in s and not isinstance(s["status"], int) or \
                    "status_any" in s and not all(isinstance(x, int) for x in s["status_any"]):
                errors.append(f"{where}.smoke: statuses must be integers")
            elif "path" in s and not (isinstance(s["path"], str) and SMOKE_PATH_RE.match(s["path"])):
                errors.append(f"{where}.smoke.path: {s['path']!r} is not an origin-form path")
            else:
                paths.append(s.get("path", "/"))
        if len(set(paths)) != len(paths):
            errors.append(f"{where}.smoke: one outcome per path")
    # A wildcard never shadows another host: refused, not ordered, so no name depends on which handler comes first or
    # on which site's certificate Caddy picks by SNI.
    for other, oid in sorted(seen_fqdns.items()):
        for wname, wid in sorted(wildcards.items()):
            if covered(wname, other):
                errors.append(f"hosts.{oid}: {other} is covered by the wildcard hosts.{wid} ({wname}): a wildcard "
                              "may not shadow another host")
    return errors


def covered(wildcard: str, name: str) -> bool:
    """Does `wildcard` (`*.<suffix>`) match `name`? Exactly one concrete label in place of the `*`, as Caddy, a
    certificate and a resolver match it; a wildcard name (itself included) is never covered."""
    head, _, suffix = name.partition(".")
    return bool(suffix) and head not in ("", "*") and "." + suffix == wildcard[1:]


def _ok_cidr(c) -> bool:
    try:
        ipaddress.ip_network(c, strict=True)
        return True
    except (ValueError, TypeError):
        return False


def _regex(value, where, errors):
    try:
        re.compile(value)
    except (re.error, TypeError) as e:
        errors.append(f"{where}: bad regex {value!r}: {e}")
    if "`" in str(value):
        errors.append(f"{where}: backticks are not allowed in regexes")


def _subtract(nets, minus):
    """CIDRs covering `nets` without `minus`. CIDRs either nest or are disjoint, so each removal
    either drops a network, splits it (address_exclude), or leaves it alone."""
    out = list(nets)
    for m in minus:
        nxt = []
        for n in out:
            if n.version != m.version or not n.overlaps(m):
                nxt.append(n)
            elif m.supernet_of(n):
                continue
            else:
                nxt.extend(n.address_exclude(m))
        out = nxt
    return out


def source_tiers(reg, profile=None):
    """The two source tiers as explicit CIDR lists (docs/standards/edge-ingress.md 5.3):
    LAN   = trusted_sources.allow - trusted_sources.exclude
    admin = LAN - admin_sources.exclude + admin_sources.include"""
    if profile:
        allow, exclude = profile["allow"], profile["exclude"]
        admin_ex, admin_in = profile["admin_exclude"], profile.get("admin_include", [])
    else:
        allow, exclude = reg["trusted_sources"]["allow"], reg["trusted_sources"]["exclude"]
        admin_ex, admin_in = reg["admin_sources"]["exclude"], reg["admin_sources"]["include"]
    net = lambda xs: [ipaddress.ip_network(x) for x in xs]  # noqa: E731
    lan = sorted(ipaddress.collapse_addresses(_subtract(net(allow), net(exclude))))
    admin = sorted(ipaddress.collapse_addresses(_subtract(lan, net(admin_ex)) + net(admin_in)))
    return lan, admin


def effective_mode(reg: dict, name: str) -> str:
    """direct | tunnel for public hosts, private for private ones."""
    h = reg["hosts"][name]
    if h["exposure"] == "private":
        return "private"
    if reg["force_tunnel"]:
        return "tunnel"
    return reg["edge_default"] if h.get("edge", "default") == "default" else h["edge"]


def zone_of(reg: dict, name: str) -> str:
    """The zone a host's record lives in: its own `zone`, else the registry's default zone."""
    return reg["hosts"][name].get("zone", reg["zone"])


def fqdn(reg: dict, name: str) -> str:
    """A host's name: `name` (default: its id) in its zone, `@` being the zone apex. Ids are stable keys
    (Caddy matcher names, dns-records.json keys, OpenTofu resource addresses); names may change."""
    h = reg["hosts"][name]
    zone, label = zone_of(reg, name), h.get("name", name)
    return zone if label == "@" else f"{label}.{zone}"


def is_wildcard(reg: dict, name: str) -> bool:
    """A host whose name is a wildcard (`*` or `*.<labels>`): it serves every single label in that place."""
    return fqdn(reg, name).startswith("*.")


def app_host(reg: dict, name: str) -> bool:
    """A Workbricks App host: its name is at or under the apps domain (COOKIELESS_DOMAINS), whatever its zone."""
    host = fqdn(reg, name)
    return any(host == d or host.endswith("." + d) for d in COOKIELESS_DOMAINS)


def zone_port(reg: dict, zone: str) -> int:
    """The listener a zone's site is on: APPS_PORT for a zone at or under the apps domain (validate() keeps every App
    host in such a zone, and nothing else is in one), DIRECT_PORT for every other."""
    return APPS_PORT if any(zone == d or zone.endswith("." + d) for d in COOKIELESS_DOMAINS) else DIRECT_PORT


def probe_name(reg: dict, name: str) -> str:
    """The one concrete name a client sends for the host: its name, or for a wildcard that name with PROBE_LABEL in
    place of the `*` (the smoke and the cert-probe cannot send a wildcard)."""
    host = fqdn(reg, name)
    return PROBE_LABEL + host[1:] if host.startswith("*.") else host


def published(reg: dict, name: str) -> bool:
    """publish (default true): false keeps a host out of Cloudflare DNS and off the tunnel listener."""
    return reg["hosts"][name].get("publish", True)


# The edge proxy's tunnel listener, as cloudflared reaches it (proxy/services.yaml edge-proxy-tunnel): it answers
# 404 for every name it does not publish (the tunnel listener's @unknown_host), so a route to it keeps the refusal.
TUNNEL_LISTENER = "http://edge-proxy-tunnel.edge.svc.cluster.local:8080"


def connector_route_problems(reg: dict, ingress: list) -> list[str]:
    """The rules of cloudflared's ingress (kubernetes/apps/apps/edge/cloudflared.yaml) that would carry an
    unpublished host's name past the edge proxy: `publish: false` means no tunnel route, and the connector routes
    most names straight to their backends, where the proxy's own refusal never runs. A rule may answer an
    unpublished name with a fixed status, or send it to the proxy's tunnel listener (TUNNEL_LISTENER), which
    refuses it; anything else is a problem. A rule covers a name as cloudflared matches it: by its exact hostname
    (case and a trailing dot ignored), by a `*.` wildcard over it (any depth), or as a catch-all, which cloudflared
    makes of a rule with no hostname, an empty one or `*`. An unpublished wildcard host is also covered by a rule for
    any one name it serves."""
    def covers(pattern, name):
        pattern = "" if pattern is None else str(pattern).strip().lower().rstrip(".")
        name = name.lower().rstrip(".")
        if pattern in ("", "*"):
            return True
        return (name == pattern or (pattern.startswith("*.") and name.endswith(pattern[1:]))
                or (name.startswith("*.") and covered(name, pattern)))

    unpublished = sorted(fqdn(reg, n) for n in reg["hosts"] if not published(reg, n))
    problems = []
    for i, rule in enumerate(ingress or []):
        service = str((rule or {}).get("service", ""))
        if service.startswith("http_status:") or service == TUNNEL_LISTENER:
            continue
        for name in unpublished:
            if covers((rule or {}).get("hostname"), name):
                problems.append(f"ingress rule {i} ({(rule or {}).get('hostname') or 'catch-all'} -> {service}) "
                                f"routes {name}, which is `publish: false`")
    return problems


def load(path: pathlib.Path = REGISTRY, text: str | None = None) -> dict:
    """The validated registry. With `text`, that exact text (main() hashes the same snapshot)."""
    reg = load_yaml_text(text) if text is not None else load_yaml(path)
    errors = validate(reg)
    if errors:
        raise RegistryError("\n".join(errors))
    return reg


def registry_digest(text: str) -> str:
    """sha256 of the registry text with CRs removed. dns.tf computes the same value with
    sha256(replace(file(...), "\\r", "")) and refuses records rendered from any other registry."""
    return hashlib.sha256(text.replace("\r", "").encode("utf-8")).hexdigest()


def dns_records(reg: dict) -> dict:
    """The DNS record each host's effective mode needs (docs/standards/edge-ingress.md section 4).
    dns.tf creates exactly these; it does not re-derive modes, so the proxy and DNS cannot disagree."""
    tunnel = f"{reg['tunnel_id']}.cfargotunnel.com"
    out = {}
    for name in sorted(reg["hosts"]):
        if not published(reg, name):
            continue  # no record at all: dns.tf refuses one for an unpublished host, even in a targeted plan
        mode = effective_mode(reg, name)
        if mode == "private":
            rec = {"type": "A", "content": reg["vip"], "proxied": False, "ttl": 60}
        elif mode == "tunnel":
            rec = {"type": "CNAME", "content": tunnel, "proxied": True, "ttl": 1}  # 1 = automatic, required while proxied
        else:
            # direct_target, not the host's zone: a direct host at a zone apex would be a CNAME to itself
            rec = {"type": "CNAME", "content": reg["direct_target"], "proxied": False, "ttl": 60}
        h = reg["hosts"][name]
        if "zone" in h or "name" in h:
            # dns.tf's default for a record without these is <id>.<default zone> in the default zone, so the
            # records of hosts that declare neither (every chifor.me host) stay exactly as they were.
            rec.update(zone=zone_of(reg, name), fqdn=fqdn(reg, name))
        out[name] = {"mode": mode, **rec}
    return out


def records_binding(registry_text: str, records: dict) -> str:
    """sha256 over the registry (CRs removed) and the records, which dns.tf recomputes as
    sha256("${registry}\n${jsonencode(records)}"): a record edited, added or dropped by hand, with the
    registry hash left intact, no longer matches. jsonencode writes compact JSON with sorted keys and
    escapes <, > and & (Go's encoder); these values never carry those, which is asserted."""
    canon = json.dumps(records, sort_keys=True, separators=(",", ":"))
    if any(c in canon for c in "<>&"):
        raise RegistryError("dns records contain <, > or &, which jsonencode would escape differently")
    return hashlib.sha256((registry_text.replace("\r", "") + "\n" + canon).encode("utf-8")).hexdigest()


def render_dns(reg: dict, registry_text: str) -> str:
    records = dns_records(reg)
    doc = {
        "_generated": "by scripts/edge/render.py from kubernetes/edge/hostnames.yaml; do not edit, run `just edge-render`",
        "registry_sha256": registry_digest(registry_text),
        "binding_sha256": records_binding(registry_text, records),
        "zone": reg["zone"],
        "tunnel_id": reg["tunnel_id"],
        "vip": reg["vip"],
        "records": records,
    }
    return json.dumps(doc, indent=2) + "\n"


def render_lan_hosts(reg: dict) -> str:
    """The names a LAN client resolves to the VIP: every host with lan_dns but a wildcard, the set the gateway resolver
    serves (scripts/edge/gateway.py). For LAN machines that do NOT use the gateway resolver (the CI runners
    keep public resolvers, ansible/roles/gitea_runner/files/20-ci-resilient-dns.conf), so their calls reach
    the edge directly instead of through Cloudflare, whose origin timeout cuts long non-streaming calls
    (~125 s, measured 2026-12-08). External clients keep the public records (dns-records.json).
    `cluster_hosts` are the cluster_dns hosts: the Talos node host entries pin them to the VIP for every pod (the
    two Talos modules read this list). `cluster_access_hosts` are every host that admits the cluster tier, pinned or
    not: an unpinned one is reached only by pods that alias it to the VIP (hostAliases), which
    scripts/edge/audit-cluster-callers.py checks. Admission and pinning are separate (ADR 0040, amendment 2026-12-14)."""
    names = lambda pred: sorted(fqdn(reg, n) for n, h in reg["hosts"].items() if pred(h))  # noqa: E731
    doc = {
        "_generated": "by scripts/edge/render.py from kubernetes/edge/hostnames.yaml; do not edit, run `just edge-render`",
        "vip": reg["vip"],
        # not the wildcard hosts: the runner role writes these into /etc/hosts, which has no wildcards (the gateway
        # resolver serves their wildcard record itself); nor an App host, which the apps VIP serves, not this one
        "hosts": sorted(fqdn(reg, n) for n, h in reg["hosts"].items()
                        if h["lan_dns"] and not is_wildcard(reg, n) and not app_host(reg, n)),
        "cluster_hosts": names(lambda h: h.get("cluster_dns")),
        "cluster_access_hosts": names(lambda h: h.get("cluster_access")),
    }
    return json.dumps(doc, indent=2) + "\n"


# --------------------------------------------------------------------------------------------
# rendering


def cluster_tier(reg, profile=None):
    """The cluster tier: pod sources admitted, with the LAN, to hosts with cluster_access (direct listener)."""
    src = profile["cluster"] if profile and "cluster" in profile else reg["cluster_sources"]
    return sorted(ipaddress.collapse_addresses(ipaddress.ip_network(c) for c in src))


def agent_tier(reg, profile=None):
    """The agent tier: the SNAT addresses of Relay agent VMs, admitted, with the LAN, to hosts with agent_access
    (direct listener). Listed one by one, as the registry has them: a reviewer reads three addresses, not a /31.
    Empty while the registry's is (the tier is closed), whatever addresses a fixture has for it."""
    if not reg["agent_sources"]:
        return []
    src = profile["agent"] if profile and "agent" in profile else reg["agent_sources"]
    return sorted({ipaddress.ip_network(c) for c in src})


def tier_matcher(host: dict) -> str:
    """The named matcher that refuses a source on a tunnel-mode host of the direct listener: @not_lan, widened by
    each tier the host admits (@not_lan_or_cluster, @not_lan_or_agent, @not_lan_or_cluster_or_agent)."""
    return ("@not_lan" + ("_or_cluster" if host.get("cluster_access") else "")
            + ("_or_agent" if host.get("agent_access") else ""))


# the agent tier's own refusal on a host that sets headers before it refuses anybody (_host_body)
AGENT_REFUSAL = "\t\t\t\trespond @agent 403"


def _peer_matchers(lan, admin, widened=(), agents=()):
    """`widened`: (matcher, extra networks) for each tier combination a host of the site uses (tier_matcher).
    `agents`: the agent tier, on a site where a host has AGENT_REFUSAL; none elsewhere, and none while it is closed."""
    lines = [
        "\t@not_lan not remote_ip " + " ".join(str(n) for n in lan),
        "\t@not_admin not remote_ip " + " ".join(str(n) for n in admin),
    ]
    for matcher, extra in widened:
        lines.append(f"\t{matcher} not remote_ip " + " ".join(str(n) for n in [*lan, *extra]))
    if agents:
        lines.append("\t@agent remote_ip " + " ".join(str(n) for n in agents))
    return lines


def _proxy(url, backend, profile, indent):
    """A reverse_proxy block for one upstream, with the header policy."""
    pad = "\t" * indent
    target = url
    if profile:
        target = profile["echo"]
    lines = [f"{pad}reverse_proxy {target} {{", f"{pad}\timport edge_upstream"]
    if backend.get("strip_cookies"):
        # no cookie reaches the upstream, and none it sets reaches the browser (COOKIELESS_DOMAINS); the host's own
        # `header -Set-Cookie` (_host_body) also covers a 101, which header_down does not, and its
        # `header -Clear-Site-Data` is the only removal of that header
        lines.append(f"{pad}\theader_up -Cookie")
        lines.append(f"{pad}\theader_down -Set-Cookie")
    if backend.get("forwarded_port"):
        # the public port, which both listeners stand for (the VIP's 443, Cloudflare's 443); the client's own
        # X-Forwarded-* were removed before routing, so this is the only value the backend sees
        lines.append(f"{pad}\theader_up X-Forwarded-Port 443")
    if profile:
        lines.append(f"{pad}\theader_up X-Test-Backend {url}")
    if backend.get("host_header"):
        lines.append(f"{pad}\theader_up Host {backend['host_header']}")
    elif url.startswith("https://"):
        # Caddy rewrites Host to the upstream's address for HTTPS upstreams unless told otherwise; the
        # backends expect the public name, as cloudflared sent it (and the dw gate requires it).
        lines.append(f"{pad}\theader_up Host {{host}}")
    tls = [k for k in ("tls_insecure_skip_verify", "tls_ca", "tls_server_name") if backend.get(k)]
    if profile and url.startswith("https://"):
        # the fixture's HTTPS echo: the same Host/SNI semantics, only the address and trust swapped
        lines[0] = f"{pad}reverse_proxy {profile['echo_tls']} {{"
        lines.append(f"{pad}\ttransport http {{")
        lines.append(f"{pad}\t\ttls_insecure_skip_verify")
        if backend.get("tls_server_name"):
            lines.append(f"{pad}\t\ttls_server_name {backend['tls_server_name']}")
        lines.append(f"{pad}\t}}")
    elif tls and not profile and url == backend.get("url"):
        lines.append(f"{pad}\ttransport http {{")
        if backend.get("tls_insecure_skip_verify"):
            lines.append(f"{pad}\t\ttls_insecure_skip_verify")
        if backend.get("tls_ca"):
            lines.append(f"{pad}\t\ttls_trust_pool file {backend['tls_ca']}")
        if backend.get("tls_server_name"):
            lines.append(f"{pad}\t\ttls_server_name {backend['tls_server_name']}")
        lines.append(f"{pad}\t}}")
    lines.append(f"{pad}}}")
    return lines


# Media ranges are independent, including across repeated Accept fields. Parameters other
# than q cannot promote q=0 to a document request. Keep in sync with navigation-cases.json.
_QUOTED = r'"(?:[^"\\]|\\.)*"'
_MEDIA_PARAM = rf"(?:[a-pr-z0-9_-][a-z0-9_-]*|q[a-z0-9_-]+)\s*=\s*(?:{_QUOTED}|[^,;\x22]+)"
_POSITIVE_Q = r"q\s*=\s*(?:1(?:\.0{0,3})?|0\.(?:[1-9][0-9]{0,2}|0[1-9][0-9]?|00[1-9]))"
_HTML_RANGE = rf"(?i)^(?:(?:[^,\x22]|{_QUOTED})*,)*\s*text/html\s*(?:;\s*(?:{_MEDIA_PARAM}|{_POSITIVE_Q})\s*)*(?:,|$)"
_MARKER_ROOT = "/etc/edge-maintenance"


def check_markers(reg, manifest):
    allowed = {n for n, h in reg["hosts"].items() if h.get("unavailable_page") and h["exposure"] == "public"}
    data = manifest.get("data") or {}
    if manifest.get("binaryData") or not isinstance(data, dict) or set(data) - allowed:
        raise RegistryError("edge-maintenance keys must be opted-in public host ids")


def _documents():
    """Only immutable page bodies go into the hashed Caddyfile. The marker is a directory mount."""
    lines = []
    for name in ("maintenance", "unavailable"):
        body = (OUTPUT.parent / "pages" / (name + ".html")).read_text(encoding="utf-8")
        style, = re.findall(r"<style>(.*?)</style>", body, re.DOTALL)
        digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
        csp = (f"default-src 'none'; style-src 'sha256-{digest}'; base-uri 'none'; "
               "form-action 'none'; frame-ancestors 'none'")
        lines += [f"(policy_{name}) {{", f'\theader Content-Security-Policy "{csp}"', "}", f"(sp_{name}) {{",
                  '\theader Content-Type "text/html; charset=utf-8"', "\trespond 503 {", "\t\tbody <<PAGE"]
        lines.extend("\t" + line if line else "" for line in body.split("\n"))
        lines += ["\tPAGE", "\t}", "}", ""]
    return lines


def _identity_host(reg, name):
    # Keep identity semantics across a record or registry id rename. The FQDN also pins tunnel-only access.
    return name == "specpulse-ai-auth" or fqdn(reg, name) == SPEC_PULSE_IDENTITY


def _availability(reg, names, listener, profile):
    """Match the failure by original Host. Only a public proxy branch can show a planned window."""
    opted = [n for n in names if reg["hosts"][n].get("unavailable_page")]
    if not opted:
        return []
    out = ["\t@sp_refresh {", "\t\tmethod GET HEAD", "\t\tnot path /auth/*", "\t}"]
    for name in opted:
        h = reg["hosts"][name]
        key = _ident(name)
        auth = _identity_host(reg, name)
        out += [f"\t@document_{key} {{", f"\t\theader_regexp Accept `{_HTML_RANGE}`",
                "\t\tnot header X-SpecPulse-Navigate *", "\t\tnot path /api /api/* /static/* /runs/live"]
        if auth:
            out.append("\t\tnot path /resources/* */.well-known/openid-configuration */token */certs */userinfo")
        out += ["\t}"]
        if h["exposure"] == "public":
            for mode in ("window", "marker"):
                out += [f"\t@{mode}_{key} {{", "\t\tfile {", f"\t\t\troot {_MARKER_ROOT}",
                        f"\t\t\ttry_files {name}", "\t\t}"]
                if mode == "window" and listener == "direct":
                    _, bypass = source_tiers(reg, profile)
                    if h.get("cluster_access"):
                        bypass = [*bypass, *cluster_tier(reg, profile)]
                    out.append("\t\tnot remote_ip " + " ".join(map(str, bypass)))
                out.append("\t}")
    out += ["\thandle_errors 502 503 504 {", "\t\troute {", *_error_log()]
    for name in opted:
        key = _ident(name)
        out.append(f"\t\t\troute @h_{key} {{")
        if reg["hosts"][name]["exposure"] == "public":
            out += [f"\t\t\t\troute @marker_{key} {{", f"\t\t\t\t\timport planned_{key}", "\t\t\t\t}"]
        out += [f"\t\t\t\timport outage_{key}", "\t\t\t}"]
    out += ["\t\t}", "\t}"]
    return out


def _error_log():
    """The first handlers of an error route (indent 3). Caddy moves HTTP errors to debug once a server has error
    routes, even on fall-through: keep the original status, its cause and its target in the filtered access log,
    without turning debug on."""
    # Never log raw error text. It can contain a URL, query data or credentials.
    return ["\t\t\tmap {err.message} {edge_failure} {",
            "\t\t\t\t~(?i)lookup|no.such.host|server.misbehaving dns",
            "\t\t\t\t~(?i)connection.refused refused",
            "\t\t\t\t~(?i)timeout|timed.out|deadline.exceeded timeout",
            "\t\t\t\t~(?i)reset|EOF|broken.pipe disconnected",
            "\t\t\t\t~(?i)tls|x509|certificate tls",
            "\t\t\t\t~(?i)no.upstreams no_upstreams",
            "\t\t\t\tdefault other",
            "\t\t\t}",
            "\t\t\tlog_append upstream_error {err.status_code}",
            "\t\t\tlog_append upstream_cause {edge_failure}",
            "\t\t\tlog_append upstream_target {http.reverse_proxy.upstream.hostport}"]


def _own_policies(indent, matcher=""):
    """An answer the edge writes itself on an App host (rule 12): the default policy, set, and WORKER_POLICY added as a
    second field. Immediate ops, in this order: the set would drop an earlier add."""
    m = f"{matcher} " if matcher else ""
    return [f'{indent}header {m}Content-Security-Policy "{APP_POLICY}"',
            f'{indent}header {m}+Content-Security-Policy "{WORKER_POLICY}"']


def _app_errors():
    """The error route of a site of App hosts, for every status: a failed request (reverse_proxy's 502, 503 or 504)
    leaves through here, past every header op of the host's route, so this sets both policy fields again (rule 12)
    and drops Server, answering the error's own status with that status as the body."""
    return ["\thandle_errors {", "\t\troute {", *_error_log(), "\t\t\theader -Server", *_own_policies("\t\t\t"),
            '\t\t\trespond "{err.status_code}"', "\t\t}", "\t}"]


def _answers(reg):
    opted = [n for n, h in sorted(reg["hosts"].items()) if h.get("unavailable_page")]
    if not opted:
        return []
    out = _documents()
    for name in opted:
        key = _ident(name)
        auth = _identity_host(reg, name)
        reason = "temporarily_unavailable" if auth else "busy"
        for mode, body in (("planned", "maintenance"), ("outage", "unavailable")):
            if mode == "planned" and reg["hosts"][name]["exposure"] != "public":
                continue
            out += [f"({mode}_{key}) {{", f"\timport policy_{body}", "\theader -Server", "\theader Retry-After 60",
                    "\theader Cache-Control no-store", "\theader X-Content-Type-Options nosniff",
                    "\theader Referrer-Policy no-referrer", f"\troute @document_{key} {{"]
            if not auth:
                out.append("\t\theader @sp_refresh Refresh 60")
            out += [f"\t\timport sp_{body}", "\t}", "\theader Content-Type application/json",
                    f'\trespond `{{"error": "{reason}"}}` 503', "}", ""]
    return out


def _window(host, name, indent):
    if host.get("unavailable_page") and host["exposure"] == "public":
        pad, key = "\t" * indent, _ident(name)
        return [f"{pad}route @window_{key} {{", f"{pad}\timport planned_{key}", pad + "}"]
    return []


def _host_body(reg, name, listener, profile):
    """The ordered handlers for one host on one listener (inside its handle block)."""
    h = reg["hosts"][name]
    mode = effective_mode(reg, name)
    b = h["backend"]
    out = ["\t\t\troute {"]
    add = out.append

    # 0. a sign-in host's answers are never stored, the edge's own refusals included: a deferred `>` header
    #    REPLACES any Cache-Control the upstream sent, so a cacheable policy (a static asset's max-age, or a
    #    mislabelled `public`) never reaches a browser or a proxy on the way. The cost is that browsers re-fetch
    #    these hosts' static assets.
    #    keep_no_transform: where the upstream's own value holds `no-transform`, the replacement says so too. `map` is
    #    evaluated when its output is used, which the deferred header does as the response head is written, so it
    #    reads the upstream's value; an answer without one (the edge's own included) gets the default
    if b.get("no_store") and b.get("keep_no_transform"):
        add("\t\t\t\tmap {http.response.header.Cache-Control} {edge_cache_control} {")
        add('\t\t\t\t\t~(?i)(^|[\\s,])no-transform([\\s,]|$) "no-store, no-transform"')
        add('\t\t\t\t\tdefault "no-store"')
        add("\t\t\t\t}")
        add("\t\t\t\theader >Cache-Control {edge_cache_control}")
    elif b.get("no_store"):
        add('\t\t\t\theader >Cache-Control "no-store"')
    # 0b. strip_cookies: no Set-Cookie leaves for the client on any answer of the host, and no Clear-Site-Data: its
    #     "cookies" type clears the cookies of the answer's registrable domain, so an App would sign the browser out of
    #     every service under chifor.me. A deletion is deferred until the response head is written, so it also covers a
    #     101 Switching Protocols, which reverse_proxy hands to its upgrade path before its own header_down runs
    #     (measured: scripts/tests/edge_runtime.py apps-upgrade), and every upstream the host's routes name
    if b.get("strip_cookies"):
        add("\t\t\t\theader -Set-Cookie")
        add("\t\t\t\theader -Clear-Site-Data")
    # 0c. an App host: every answer leaves with a policy and worker-src 'none' (rule 12). Both deferred, so they cover
    #     the 403 below and the router's answers: `?` sets the default only on an answer that has none, so the
    #     router's own policy is kept, and `+` adds WORKER_POLICY beside whichever it has. The add comes first: the
    #     last deferred op wraps the answer innermost and runs first, so the `?` still sees an answer without a
    #     policy; and in one block the `?` would make the add conditional too. A failed request skips both: the
    #     site's error route (_app_errors) sets them there
    if app_host(reg, name):
        add("\t\t\t\theader {")
        add(f'\t\t\t\t\t+Content-Security-Policy "{WORKER_POLICY}"')
        add("\t\t\t\t\tdefer")
        add("\t\t\t\t}")
        add(f'\t\t\t\theader ?Content-Security-Policy "{APP_POLICY}"')
    headers_first = len(out) > 1
    # 1. who may reach the host at all on this listener: admin surfaces (private hosts, Access-gated
    #    hosts still in the tunnel) the admin tier; other tunnel-mode hosts the LAN tier
    refusal = None
    if listener == "direct" and (mode == "private" or (mode == "tunnel" and h["access_gated"])):
        refusal = "@not_admin"
    elif listener == "direct" and mode == "tunnel":
        refusal = tier_matcher(h)  # the LAN, and each tier the host admits
    if refusal:
        add(f"\t\t\t\trespond {refusal} 403")
    # 1b. the agent tier is refused by the same bare 403 on every host that does not admit it: where the host's own
    #     header directives (0 to 0c) stand before the refusal, one more line stands before them, for that tier alone.
    #     Everybody else's refusal keeps the host's headers. On an App host this is the one answer without a policy,
    #     and it only goes to addresses that no App page is ever served to
    if refusal and headers_first and not h.get("agent_access") and agent_tier(reg, profile):
        out.insert(1, AGENT_REFUSAL)
    # 2. the raw-URI guard
    if h.get("uri_guard"):
        add("\t\t\t\trespond @uri_unsafe 404")
    # 3. restricted paths, before the public route
    for i, rp in enumerate(h.get("restricted_paths") or []):
        m = f"@rp_{_ident(name)}_{i}"
        if listener == "direct":
            add(f"\t\t\t\trespond {m}_not_admin 403")
        elif rp["exposure"] == "private":
            add(f"\t\t\t\trespond {m} 404")
        # tunnel + access_gated: Cloudflare Access's path application gates it at the edge
    # 4. authentication, before any proxying
    if h["auth"] == "authelia":
        add("\t\t\t\timport edge_authelia")
    # 5. the backend(s)
    if "respond" in b:
        add(f"\t\t\t\trespond \"{b['respond']}\" 200")
    elif h.get("routes"):
        for i, r in enumerate(h["routes"]):
            add(f"\t\t\t\thandle @rt_{_ident(name)}_{i} {{")
            if r["to"] == "404":
                add("\t\t\t\t\trespond 404")  # answered here, never proxied
            else:
                url = b["url"] if r["to"] == "default" else r["to"]
                # strip_cookies is the host's rule: it holds on every upstream the host's routes name
                be = b if r["to"] == "default" else {"url": url, "strip_cookies": bool(b.get("strip_cookies"))}
                if r.get("max_body"):
                    # this route's request-body cap: a larger body is refused (413) before the upstream reads past it
                    add("\t\t\t\t\trequest_body {")
                    add(f"\t\t\t\t\t\tmax_size {r['max_body']}")
                    add("\t\t\t\t\t}")
                out.extend(_window(h, name, 5))
                out.extend(_proxy(url, be, profile, 5))
            add("\t\t\t\t}")
        add("\t\t\t\thandle {")
        if h["routes_default"] == "404":
            add("\t\t\t\t\trespond 404")
        else:
            out.extend(_window(h, name, 5))
            out.extend(_proxy(b["url"], b, profile, 5))
        add("\t\t\t\t}")
    else:
        out.extend(_window(h, name, 4))
        out.extend(_proxy(b["url"], b, profile, 4))
    add("\t\t\t}")
    return out


def _ident(name):
    return name.replace("-", "_")


def _site_matchers(reg, names, lan, admin, widened=(), agents=()):
    lines = _peer_matchers(lan, admin, widened, agents)
    lines.append(f"\t@uri_unsafe vars_regexp {{http.request.orig_uri}} `{URI_GUARD}`")
    for name in names:
        h = reg["hosts"][name]
        lines.append(f"\t@h_{_ident(name)} host {fqdn(reg, name)}")
        for i, r in enumerate(h.get("routes") or []):
            lines.append(f"\t@rt_{_ident(name)}_{i} path_regexp `{r['match']['path_regexp']}`")
        for i, rp in enumerate(h.get("restricted_paths") or []):
            m = f"@rp_{_ident(name)}_{i}"
            rx = f"(?i){rp['path_regexp']}" if not rp["path_regexp"].startswith("(?i)") else rp["path_regexp"]
            lines.append(f"\t{m} path_regexp `{rx}`")
            lines.append(f"\t{m}_not_admin {{")
            lines.append(f"\t\tpath_regexp `{rx}`")
            lines.append("\t\tnot remote_ip " + " ".join(str(n) for n in admin))
            lines.append("\t}")
    return lines


def _direct_site(reg, address, pair, names, lan, admin, profile):
    """One TLS site block, on the direct listener or, for App hosts, the apps one: its certificate pair (cert file, key
    file), the header policy and the handlers of `names`."""
    o = [f"{address} {{", f"\ttls {pair[0]} {pair[1]}", "\timport edge_log"]
    apps = [n for n in names if app_host(reg, n)]
    if apps and apps != names:  # validate() keeps App hosts in zones of their own
        raise RegistryError(f"the site {address} mixes App hosts {apps} with others: its error route is the Apps'")
    ports = {int(a.strip().rsplit(":", 1)[1]) for a in address.split(",")}
    if apps and ports != {APPS_PORT}:
        raise RegistryError(f"the site {address}: App hosts listen on :{APPS_PORT} only (their 1 MiB heads, LAN only)")
    if not apps and ports != {DIRECT_PORT}:
        raise RegistryError(f"the site {address}: only App hosts listen on :{APPS_PORT}; every other site on "
                            f":{DIRECT_PORT}")
    # one matcher per tier combination this site's hosts use, each written once; none when no host admits a tier
    widened = []
    for matcher in sorted({tier_matcher(reg["hosts"][n]) for n in names} - {"@not_lan"}):
        extra = [*(cluster_tier(reg, profile) if "_or_cluster" in matcher else []),
                 *(agent_tier(reg, profile) if "_or_agent" in matcher else [])]
        widened.append((matcher, extra))
    bodies = {n: _host_body(reg, n, "direct", profile) for n in names}
    agents = agent_tier(reg, profile) if any(AGENT_REFUSAL in body for body in bodies.values()) else []
    o.extend(_site_matchers(reg, names, lan, admin, widened, agents))
    o.extend(_availability(reg, names, "direct", profile))
    if apps:
        o.extend(_app_errors())
    o.append("\troute {")
    for hdr in STRIP_ALWAYS + STRIP_DIRECT:
        o.append(f"\t\trequest_header -{hdr}")
    o.append("\t\theader -Server")
    for name in names:
        o.append(f"\t\thandle @h_{_ident(name)} {{")
        o.extend(bodies[name])
        o.append("\t\t}")
    # a name the site does not serve: on the catch-all, also every name at or under the apps domain (the App zones'
    # sites are on APPS_PORT)
    o += ["\t\thandle {", *_own_policies("\t\t\t"), "\t\t\trespond 404", "\t\t}", "\t}", "}", ""]
    return o


def render(reg: dict, profile: dict | None = None) -> str:
    """The Caddyfile for the registry. `profile` swaps backends/ranges for the docker fixture."""
    lan, admin = source_tiers(reg, profile)
    tunnel_trusted = list(reg["tunnel_trusted_proxies"])
    authelia = AUTHELIA
    if profile:
        tunnel_trusted, authelia = profile["tunnel_trusted"], profile["authelia"]
    names = sorted(reg["hosts"])
    # The tunnel listener serves the public hosts that are published: an unpublished host has no tunnel route, so
    # its name is an unknown host there (404) whatever force_tunnel or edge_default say.
    public = [n for n in names if reg["hosts"][n]["exposure"] == "public" and published(reg, n)]

    o: list[str] = []
    w = o.append
    w("# GENERATED by scripts/edge/render.py from kubernetes/edge/hostnames.yaml. Do not edit:")
    w("# change the registry and run `just edge-render`. Semantics: docs/standards/edge-ingress.md.")
    if profile:
        w("# TEST PROFILE: backends, auth and source ranges replaced for the docker fixture.")
    w("{")
    w("\tadmin localhost:2019")
    w("\tlog default {")
    w("\t\toutput stdout")
    w("\t\tformat filter {")
    w("\t\t\twrap json")
    w("\t\t\tfields {")
    _log_uri_filter(w)
    for hname in LOG_REDACT:
        w(f"\t\t\t\trequest>headers>{hname} delete")
    for field in LOG_DELETE:
        w(f"\t\t\t\t{field} delete")
    w("\t\t\t}")
    w("\t\t}")
    w("\t}")
    w("\tauto_https off")
    w("\tgrace_period 90s")
    # HTTP metrics on (Caddy 2.10+ needs the global option), WITHOUT per_host: on a TLS server Caddy
    # labels every Host it is sent, so once the WAN reaches :8443 a scanner could grow Caddy's memory and
    # Prometheus without bound. Per-host traffic is in the access log; the alerts read per listener.
    w("\tmetrics")
    w("\tservers :8443 {")
    w("\t\tname direct")
    w("\t\tprotocols h1 h2")
    w("\t\ttimeouts {")
    w("\t\t\tread_header 10s")
    w("\t\t\tidle 5m")
    w("\t\t}")
    # A server option, read before the Host: every :8443 site shares it, and Authelia's buffers are sized to it
    # (test_authelia_server_buffers.py). The App hosts are not here: they have the apps listener below.
    w("\t\tmax_header_size 64KB")
    w("\t}")
    # The apps listener (APPS_PORT, the Apps VIP's :443): the App zones' sites only. 1 MiB heads (Workbricks decision
    # 0012): one App's ~700 KiB of domain cookies cannot make the others fail with 431. No site here asks Authelia.
    # OPEN exception to Workbricks rule 12 (ADR 0040, amendment 2026-12-26): Go answers a head past the limit plus
    # 4 KiB with its own 431, text/plain, before any handler, so it carries no policy, and no limit removes it; this
    # one only raises the bar from 64 KB to 1 MiB. The limit counts the request line, so a long URL reaches it as well
    # as a Path-scoped cookie flood. It stays open until the edge's over-limit answer carries the policy or makes no
    # document.
    w(f"\tservers :{APPS_PORT} {{")
    w("\t\tname apps")
    w("\t\tprotocols h1 h2")
    w("\t\ttimeouts {")
    w("\t\t\tread_header 10s")
    w("\t\t\tidle 5m")
    w("\t\t}")
    w("\t\tmax_header_size 1MiB")
    w("\t}")
    w("\tservers :8080 {")
    w("\t\tname tunnel")
    w("\t\tprotocols h1")
    w("\t\ttrusted_proxies static " + " ".join(tunnel_trusted))
    w("\t\tclient_ip_headers CF-Connecting-IP")
    w("\t\ttimeouts {")
    w("\t\t\tread_header 10s")
    w("\t\t\tidle 5m")
    w("\t\t}")
    w("\t\tmax_header_size 64KB")
    w("\t}")
    w("\tservers :8081 {")
    w("\t\tname redirect")
    w("\t\tprotocols h1")
    w("\t\ttimeouts {")
    w("\t\t\tread_header 10s")
    w("\t\t\tidle 1m")
    w("\t\t}")
    w("\t}")
    w("}")
    w("")
    # snippets
    w("(edge_log) {")
    w("\tlog {")
    w("\t\toutput stdout")
    w("\t\tformat filter {")
    w("\t\t\twrap json")
    w("\t\t\tfields {")
    _log_uri_filter(w)
    for hname in LOG_REDACT:
        w(f"\t\t\t\trequest>headers>{hname} delete")
    for field in LOG_DELETE:
        w(f"\t\t\t\t{field} delete")
    w("\t\t\t}")
    w("\t\t}")
    w("\t}")
    w("}")
    w("")
    w("(edge_upstream) {")
    w("\theader_up CF-Connecting-IP {client_ip}")
    w("\theader_up X-Real-IP {client_ip}")
    w("\theader_up X-Forwarded-For {client_ip}")
    w("\theader_up X-Forwarded-Proto https")
    w("\theader_up X-Forwarded-Host {host}")
    w("\tstream_close_delay 5m")
    w("}")
    w("")
    w("(edge_authelia) {")
    w(f"\tforward_auth {authelia} {{")
    w("\t\turi /api/authz/forward-auth")
    w("\t\tcopy_headers Remote-User Remote-Groups Remote-Email Remote-Name")
    w("\t\theader_up CF-Connecting-IP {client_ip}")
    w("\t\theader_up X-Forwarded-Proto https")
    w("\t\theader_up X-Forwarded-Host {host}")
    w("\t\theader_up X-Forwarded-For {client_ip}")
    w("\t\theader_up X-Real-IP {client_ip}")
    w("\t}")
    w("}")
    w("")

    o.extend(_answers(reg))
    # :8443 direct, the default zone: the catch-all site (`https://:8443`: no SNI, or a name no active site lists,
    # gets its pair, and an unknown Host its 404), reading its pair from its Secret mount as it always has.
    z = reg["zones"][reg["zone"]]
    base = [n for n in names if zone_of(reg, n) == reg["zone"]]
    # the names the base pair must cover, one line cert-reloader.sh reads (base_names): it refuses a base pair that
    # does not cover each of them, so a valid pair for another domain never replaces the working one
    w("# The base pair's names: cert-reloader.sh loads a new base pair only if it covers every one.")
    w(BASE_NAMES_MARK + " ".join(fqdn(reg, n) for n in base))
    o.extend(_direct_site(reg, "https://:8443", (f"{z['cert_dir']}/tls.crt", f"{z['cert_dir']}/tls.key"),
                          base, lan, admin, profile))
    # Every other zone's site (render_sites; :8443, or :8444 for an App zone) names its hosts, so Caddy selects that
    # zone's pair by SNI; routing and trust follow Host and the TCP peer as before. It is imported only while its
    # pointer exists (STAGED_DIR).
    # :8444 apps: the catch-all of the Apps VIP's listener, on the base pair. The App zones' sites (site files) serve
    # their names; this answers every other name, and the Apps' own until their pair is active, with a 404 and both
    # policy fields (_own_policies, rule 12). It keeps the listener up whatever is staged (the Service, the
    # cert-probe), and serves no host.
    w(f"# :{APPS_PORT} apps (the Apps VIP's :443): a name no active App zone's site serves gets a 404 and the policy.")
    w(f"https://:{APPS_PORT} {{")
    w(f"\ttls {z['cert_dir']}/tls.crt {z['cert_dir']}/tls.key")
    w("\timport edge_log")
    w("\troute {")
    w("\t\theader -Server")
    o.extend(_own_policies("\t\t"))
    w("\t\trespond 404")
    w("\t}")
    w("}")
    w("")
    w("# The other registry zones' sites (site-<certificate>.caddy beside this file; :8443, or :8444 for an App zone):")
    w("# cert-reloader.sh writes a zone's pointer here only after validating that zone's pair on its own and staging")
    w("# it. Until then the catch-all site of its listener answers the zone's names, with its own pair and a 404.")
    w(SITE_IMPORT)
    w("")

    # :8080 tunnel (public hosts only)
    w("http://:8080 {")
    w("\timport edge_log")
    o.extend(_site_matchers(reg, public, lan, admin))
    o.extend(_availability(reg, public, "tunnel", profile))
    w("\t@unknown_host not host " + " ".join(fqdn(reg, n) for n in public))
    w("\t@cf_client_bad expression `{client_ip} == {remote_host}`")
    w(f"\t@cf_client_shape not vars_regexp {{http.request.header.CF-Connecting-IP}} `{CF_IP_SHAPE}`")
    w("\t@cf_client_multi vars_regexp {http.request.header.CF-Connecting-IP} `,`")
    w("\t@cf_visitor_missing not header Cf-Visitor *")
    w("\t@cf_visitor_http header_regexp Cf-Visitor `\"scheme\"\\s*:\\s*\"http\"`")
    w("\troute {")
    w("\t\trespond @unknown_host 404")
    w("\t\trespond @cf_client_shape 400")
    w("\t\trespond @cf_client_bad 400")
    w("\t\trespond @cf_client_multi 400")
    w("\t\trespond @cf_visitor_missing 400")
    w("\t\tredir @cf_visitor_http https://{host}{uri} 308")
    for hdr in STRIP_ALWAYS:
        w(f"\t\trequest_header -{hdr}")
    w("\t\theader -Server")
    for name in public:
        w(f"\t\thandle @h_{_ident(name)} {{")
        o.extend(_host_body(reg, name, "tunnel", profile))
        w("\t\t}")
    w("\t\thandle {")
    w("\t\t\trespond 404")
    w("\t\t}")
    w("\t}")
    w("}")
    w("")

    # :8081 redirect (trusted sources only)
    w("http://:8081 {")
    w("\timport edge_log")
    o.extend(_peer_matchers(lan, admin))
    w("\t@unknown_host not host " + " ".join(fqdn(reg, n) for n in names))
    # every name at or under the apps domain (app_host(): its base and any depth, as the :8443 fallbacks cover them;
    # Caddy's host matcher takes one label per `*`), in any case, with or without the root's dot
    domains = "|".join(re.escape(d) for d in sorted(COOKIELESS_DOMAINS))
    w(f"\t@app_hosts vars_regexp {{http.request.host}} `(?i)^(.+\\.)?({domains})\\.?$`")
    w("\troute {")
    o.extend(_own_policies("\t\t", "@app_hosts"))  # an App host's 404, 403 and 308 carry both too (rule 12)
    w("\t\trespond @unknown_host 404")
    w("\t\trespond @not_lan 403")
    w("\t\tredir https://{host}{uri} 308")
    w("\t}")
    w("}")
    w("")
    w("http://:8082 {")
    w("\t@draining file {")
    w("\t\troot /config")
    w("\t\ttry_files drain shutdown")
    w("\t}")
    w("\troute {")
    w("\t\trespond @draining \"draining\" 503")
    w("\t\trespond /healthz \"ok\" 200")
    w("\t\trespond 404")
    w("\t}")
    w("}")
    w("")
    # The sidecars' metrics are files; file_server sends no Content-Type for a name without an
    # extension, and Prometheus 3 refuses such a scrape, so set the text exposition type.
    w("http://:9180 {")
    w("\troute {")
    w("\t\thandle /reloader-metrics {")
    w("\t\t\troot * /config/reloader")
    w("\t\t\trewrite * /metrics")
    w(f"\t\t\theader Content-Type \"{PROM_TEXT}\"")
    w("\t\t\tfile_server")
    w("\t\t}")
    w("\t\thandle /probe-metrics {")
    w("\t\t\troot * /config/reloader")
    w("\t\t\trewrite * /probe")
    w(f"\t\t\theader Content-Type \"{PROM_TEXT}\"")
    w("\t\t\tfile_server")
    w("\t\t}")
    w("\t\tmetrics /metrics")
    w("\t}")
    w("}")
    return "\n".join(o) + "\n"


def site_file(reg: dict, zone: str) -> str:
    return f"site-{reg['zones'][zone]['certificate']}.caddy"


def render_sites(reg: dict, profile: dict | None = None) -> dict[str, str]:
    """{file name: text}: the site of every registry zone other than the default one that has hosts, on its listener
    (zone_port). Each reads the pair cert-reloader.sh staged for it, and is loaded only through its pointer
    (SITE_IMPORT)."""
    lan, admin = source_tiers(reg, profile)
    names = sorted(reg["hosts"])
    out = {}
    for zone in sorted(z for z in reg["zones"] if z != reg["zone"]):
        in_zone = [n for n in names if zone_of(reg, n) == zone]
        if not in_zone:
            continue
        cert = reg["zones"][zone]["certificate"]
        pem = f"{STAGED_DIR}/{cert}.pem"
        port = zone_port(reg, zone)
        o = ["# GENERATED by scripts/edge/render.py from kubernetes/edge/hostnames.yaml. Do not edit:",
             "# change the registry and run `just edge-render`. Semantics: docs/standards/edge-ingress.md.",
             f"# The :{port} site of zone {zone}. Its pair is the copy of Certificate {cert} that cert-reloader.sh",
             f"# validated on its own and staged at {pem} (the certificate, then its key); the Caddyfile",
             f"# imports this file only through the pointer the reloader writes after that ({SITE_IMPORT})."]
        if profile:
            o.append("# TEST PROFILE: backends, auth and source ranges replaced for the docker fixture.")
        o.append("")
        o.extend(_direct_site(reg, ", ".join(f"https://{fqdn(reg, n)}:{port}" for n in in_zone), (pem, pem),
                              in_zone, lan, admin, profile))
        out[site_file(reg, zone)] = "\n".join(o)
    return out


def render_all(reg: dict, profile: dict | None = None) -> str:
    """The Caddyfile with every site file after it: what Caddy serves once every zone's pair is active."""
    return render(reg, profile) + "".join(text for _, text in sorted(render_sites(reg, profile).items()))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--registry", type=pathlib.Path, default=REGISTRY)
    ap.add_argument("--out", type=pathlib.Path, default=OUTPUT)
    ap.add_argument("--dns-out", type=pathlib.Path, default=DNS_OUTPUT)
    ap.add_argument("--lan-hosts-out", type=pathlib.Path, default=LAN_HOSTS_OUTPUT)
    ap.add_argument("--check", action="store_true", help="fail if any output differs from the render")
    ap.add_argument("--validate", action="store_true", help="validate the registry only")
    ap.add_argument("--test-profile", type=pathlib.Path, help="docker fixture overrides (JSON)")
    args = ap.parse_args(argv)
    try:
        # ONE read: dns-records.json carries the hash of exactly the text that was validated and
        # rendered, so an editor saving the file mid-render cannot pair old records with a new hash.
        registry_text = args.registry.read_bytes().decode("utf-8")
        reg = load(args.registry, registry_text)
        check_markers(reg, load_yaml(OUTPUT.parent / "maintenance.yaml"))
    except RegistryError as e:
        print(f"edge registry invalid:\n{e}", file=sys.stderr)
        return 1
    if args.validate:
        print(f"edge registry ok: {len(reg['hosts'])} hosts")
        return 0
    profile = None
    if args.test_profile is not None:
        profile = json.loads(args.test_profile.read_text())
        if not isinstance(profile, dict) or not profile:
            print(f"{args.test_profile}: a test profile must be a non-empty JSON object", file=sys.stderr)
            return 1
    outputs = [(args.out, render(reg, profile))]
    sites = render_sites(reg, profile)
    outputs += [(args.out.parent / name, text) for name, text in sorted(sites.items())]
    # a site file the registry no longer renders (a zone removed, a certificate renamed) is stale too
    extra = [p for p in sorted(args.out.parent.glob("site-*.caddy")) if p.name not in sites]
    if args.test_profile is None:  # a fixture render never touches the production DNS file
        outputs.append((args.dns_out, render_dns(reg, registry_text)))
        outputs.append((args.lan_hosts_out, render_lan_hosts(reg)))
    if args.check:
        stale = [p for p, text in outputs if (p.read_text(encoding="utf-8") if p.exists() else "") != text]
        for p in stale:
            print(f"{p} is stale: run `just edge-render`", file=sys.stderr)
        for p in extra:
            print(f"{p} is not rendered from the registry: run `just edge-render`", file=sys.stderr)
        if stale or extra:
            return 1
        for p, _ in outputs:
            print(f"{p} is up to date")
        return 0
    for p, text in outputs:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {p}")
    for p in extra:
        p.unlink()
        print(f"removed {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
