"""Unit tests for scripts/edge/render.py and the edge registry (kubernetes/edge/hostnames.yaml).

    python3 -m unittest scripts.tests.test_edge_render

What Caddy then DOES with the rendered config is tested by scripts/tests/edge_runtime.py (docker).
"""
import base64
import copy
import hashlib
import ipaddress
import json
import pathlib
import re
import sys
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import render  # noqa: E402

FROZEN = ROOT / "scripts/tests/fixtures/edge/cloudflared-ingress-2026-10-27.yaml"

# Differences from the frozen cloudflared routing that are intended, each with its reason.
INTENDED = {
    # dw terminals: cloudflared sent Host: <IP>; the edge keeps Host and SNI dwN.chifor.me, which the
    # dev-worker gate answers and its WebSocket Origin check expects (role dev_worker, Caddyfile.j2).
    **{f"dw{i}": "host-sni" for i in range(1, 5)},
    # vault /admin: gated by a Cloudflare Access PATH app today, not a cloudflared rule; the edge
    # restricts it to trusted sources on the direct listener.
    "vault": "restricted-path",
    # new: the outside probe's target, a fixed answer naming the peer.
    "edge-canary": "new",
    # new (2026-11-27, owner decision 2026-11-26): the first private host, specpulse's own login; never in the tunnel.
    "specpulse": "new",
    # new (2026-12-11, ADR 0046): pi-web, Access-gated in the tunnel like dsh; its cloudflared route is in today's
    # manifest (apps/edge/cloudflared.yaml), not in the October fixture.
    "pi": "new",
    # new (2026-12-14, plans/2026-12-14-specpulse-hosted-signin.md): hosted SpecPulse at specpulse.ai and its
    # Keycloak at auth.specpulse.ai; cloudflared routes both to the proxy's tunnel listener (phase 4), not in the
    # October fixture.
    "specpulse-ai": "new",
    "specpulse-ai-auth": "new",
    # new (2026-12-25): the Workbricks cell c1's Apps, *.c1.sandbox.chifor.me, LAN admin tier only, straight to the
    # cell's sandbox-router (an interim shortcut until a cell Gateway); never in the tunnel.
    "sandbox-c1-apps": "new",
}
# cloudflared hostnames the registry deliberately does not carry.
DROPPED = {
    "strive.place": "vestigial: strive.place rides cloudflared-strive on another Cloudflare account",
    "id.strive.place": "vestigial: never live (the real host is auth.strive.place, another tunnel)",
    "agentforge.chifor.me": "retired with AgentForge on 2026-10-31 (plans/2026-10-31-retire-agentforge-plan.md)",
}


def committed():
    return render.load()


def raw():
    with open(render.REGISTRY, encoding="utf-8") as f:
        return yaml.safe_load(f)


def cloudflared_ingress():
    """The connector's ingress rules as committed (cloudflared.yaml, ConfigMap cloudflared-config)."""
    docs = yaml.safe_load_all((ROOT / "kubernetes/apps/apps/edge/cloudflared.yaml").read_text(encoding="utf-8"))
    cm = next(d for d in docs if isinstance(d, dict) and d.get("kind") == "ConfigMap"
              and d["metadata"]["name"] == "cloudflared-config")
    return yaml.safe_load(cm["data"]["config.yaml"])["ingress"]


def zoned(reg, hid="ex-apex", zone="example.net", name="@", cert_dir="/certs-example", **fields):
    """`reg` with a second zone and a public tunnel host in it (a copy of router, without the cluster tier)."""
    reg["zones"].setdefault(zone, {"cert_dir": cert_dir, "certificate": cert_dir.strip("/")})
    h = copy.deepcopy(reg["hosts"]["router"])
    for k in ("cluster_access", "cluster_dns"):
        h.pop(k, None)
    h.update(zone=zone, name=name, edge="tunnel", backend={"url": f"http://{hid}.svc:80"}, **fields)
    reg["hosts"][hid] = h
    return reg


class RegistrySchema(unittest.TestCase):
    def test_committed_registry_is_valid(self):
        self.assertEqual(render.validate(raw()), [])

    def assert_rejected(self, mutate, fragment):
        reg = raw()
        mutate(reg)
        errors = render.validate(reg)
        self.assertTrue(any(fragment in e for e in errors), f"expected {fragment!r} in {errors}")

    def test_unknown_top_key(self):
        self.assert_rejected(lambda r: r.update(extra=1), "unknown key 'extra'")

    def test_unknown_host_key(self):
        self.assert_rejected(lambda r: r["hosts"]["router"].update(timeout=5), "unknown key 'timeout'")

    def test_missing_security_field(self):
        self.assert_rejected(lambda r: r["hosts"]["router"].pop("auth"), "missing 'auth'")
        self.assert_rejected(lambda r: r["hosts"]["router"].pop("exposure"), "missing 'exposure'")

    def test_bad_values(self):
        self.assert_rejected(lambda r: r["hosts"]["router"].update(exposure="internal"), "public or private")
        self.assert_rejected(lambda r: r["hosts"]["router"].update(auth="maybe"), "native, authelia or none")
        self.assert_rejected(lambda r: r.update(edge_default="cloudflare"), "edge_default")

    def test_private_host_never_in_tunnel(self):
        def m(r):
            r["hosts"]["proxmox"].update(exposure="private", access_gated=False)
        self.assert_rejected(m, "private hosts are never in the tunnel")

    def test_access_gated_cannot_go_direct_without_a_gate(self):
        self.assert_rejected(lambda r: r["hosts"]["proxmox"].update(edge="direct"), "access_gated host cannot be direct")
        self.assert_rejected(lambda r: r["hosts"]["dw1"].update(edge="default") or r.update(edge_default="direct"),
                             "access_gated host cannot be direct")

    def test_access_gated_authelia_host_may_go_direct(self):
        reg = raw()
        reg["hosts"]["prometheus"]["edge"] = "direct"
        self.assertEqual(render.validate(reg), [])

    def test_cluster_access_only_on_native_nongated_nonadmin_hosts(self):
        self.assert_rejected(lambda r: r["hosts"]["proxmox"].update(cluster_access=True),
                             "cluster_access is refused on an access_gated host")
        self.assert_rejected(lambda r: r["hosts"]["vault"].update(cluster_access=True),
                             "cluster_access is refused on an admin-tier host")
        self.assert_rejected(lambda r: r["hosts"]["specpulse"].update(cluster_access=True),
                             "cluster_access is refused on an admin-tier host")
        self.assert_rejected(lambda r: r["hosts"]["status"].update(cluster_access=True),
                             "cluster_access needs auth native")
        self.assert_rejected(lambda r: r["hosts"]["router"].update(cluster_access="yes"),
                             "cluster_access: must be a bool")
        reg = raw()
        self.assertEqual(sorted(n for n, h in reg["hosts"].items() if h.get("cluster_access")),
                         ["relay", "router", "specpulse-ai", "specpulse-ai-auth"])
        # pinned on the nodes: router and relay only (the specpulse.ai names are aliased by their two pods)
        self.assertEqual(sorted(n for n, h in reg["hosts"].items() if h.get("cluster_dns")), ["relay", "router"])

    def test_cluster_access_needs_lan_dns(self):
        self.assert_rejected(lambda r: r["hosts"]["router"].update(lan_dns=False), "needs lan_dns: true")

    def test_cluster_access_stays_valid_in_the_direct_emergency_variant(self):
        # edge_default: direct (the runbook's switch) must still validate; a direct host has no source gate,
        # so the flag is inert there and the cluster matcher is not used by the direct router handler.
        reg = raw()
        reg["edge_default"] = "direct"
        self.assertEqual(render.validate(reg), [])
        for name in ("router", "relay"):
            reg2 = raw()
            reg2["hosts"][name]["edge"] = "direct"
            self.assertEqual(render.validate(reg2), [])

    def test_cluster_sources_are_cidrs_and_disjoint_from_the_lan(self):
        self.assert_rejected(lambda r: r.update(cluster_sources=["nope"]), "is not a CIDR")
        self.assert_rejected(lambda r: r.update(cluster_sources=[]), "cluster_sources")
        self.assert_rejected(lambda r: r.update(cluster_sources=["192.168.0.0/24"]), "overlaps the LAN tier")
        self.assert_rejected(lambda r: r.update(cluster_sources=["192.168.50.64/26"]), "overlaps the LAN tier")

    def test_authelia_needs_group(self):
        self.assert_rejected(lambda r: r["hosts"]["dsh"].pop("authelia_group"), "needs authelia_group")

    def test_auth_none_only_for_public_respond(self):
        self.assert_rejected(lambda r: r["hosts"]["edge-canary"].update(auth="native"), "must be auth none")

    def test_private_auth_none_only_for_a_fixed_answer(self):
        # the canary must be able to rehearse every mode, private included
        reg = raw()
        reg["hosts"]["edge-canary"]["exposure"] = "private"
        reg["hosts"]["edge-canary"].pop("edge")
        self.assertEqual(render.validate(reg), [])
        body = "\n".join(render._host_body(reg, "edge-canary", "direct", None))
        self.assertLess(body.index("respond @not_admin 403"), body.index('respond "edge-canary ok'))

        def private_upstream(r):
            r["hosts"]["status"].update(exposure="private", auth="none")
            r["hosts"]["status"].pop("edge", None)
        self.assert_rejected(private_upstream, "auth none on a private host is only for a fixed respond backend")

    def test_backend_url_shape(self):
        self.assert_rejected(lambda r: r["hosts"]["router"]["backend"].update(url="http://x/path"), "scheme://host[:port] only")
        self.assert_rejected(lambda r: r["hosts"]["router"]["backend"].update(tls_server_name="x"), "tls_* options need an https url")

    def test_bad_cidr(self):
        self.assert_rejected(lambda r: r["trusted_sources"]["allow"].append("192.168.0.1/23"), "is not a CIDR")

    def test_bad_regex_and_backticks(self):
        self.assert_rejected(lambda r: r["hosts"]["id"]["routes"][0]["match"].update(path_regexp="(unclosed"), "bad regex")
        self.assert_rejected(lambda r: r["hosts"]["id"]["routes"][0]["match"].update(path_regexp="a`b"), "backticks")

    def test_routes_default_required(self):
        self.assert_rejected(lambda r: r["hosts"]["id"].pop("routes_default"), "routes_default: backend or 404")

    def test_access_gated_needs_real_auth(self):
        self.assert_rejected(lambda r: r["hosts"]["proxmox"].update(auth="none"), "access_gated host needs authelia or native")

    def test_security_options_are_typed(self):
        self.assert_rejected(lambda r: r["hosts"]["proxmox"]["backend"].update(tls_insecure_skip_verify="false"),
                             "must be a bool")
        self.assert_rejected(lambda r: r["hosts"]["dw1"]["backend"].update(tls_server_name="dw1.chifor.me }"),
                             "is not a plain token")
        self.assert_rejected(lambda r: r["hosts"]["edge-canary"]["backend"].update(respond='ok" 200\n}'),
                             "words, '=' and {remote_host} only")
        self.assert_rejected(lambda r: r["hosts"]["router"]["smoke"].update(status="200"), "statuses must be integers")

    def test_duplicate_keys_are_refused_by_load(self):
        text = render.REGISTRY.read_text(encoding="utf-8")
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            dup_host = pathlib.Path(d) / "dup-host.yaml"
            i = text.index("  router:\n")
            j = text.index("\n  relay:\n")
            dup_host.write_text(text + "\n" + text[i:j].replace("edge: default", "edge: direct") + "\n", encoding="utf-8")
            with self.assertRaises(render.RegistryError):
                render.load(dup_host)
            dup_field = pathlib.Path(d) / "dup-field.yaml"
            dup_field.write_text(text.replace("  router:\n    exposure: public\n",
                                              "  router:\n    exposure: private\n    exposure: public\n"), encoding="utf-8")
            with self.assertRaises(render.RegistryError):
                render.load(dup_field)

    def test_invalid_host_label(self):
        self.assert_rejected(lambda r: r["hosts"].update({"Bad_Name": copy.deepcopy(r["hosts"]["router"])}), "invalid DNS label")


class ZonesAndPublish(unittest.TestCase):
    """Hosts keyed by stable ids in several zones; publish: false as a staging state (ADR 0040, 2026-12-14)."""

    def assert_rejected(self, reg, fragment):
        errors = render.validate(reg)
        self.assertTrue(any(fragment in e for e in errors), f"expected {fragment!r} in {errors}")

    def test_fqdn_defaults_to_the_id_in_the_default_zone(self):
        reg = zoned(committed())
        self.assertEqual(render.fqdn(reg, "router"), "router.chifor.me")
        self.assertEqual(render.fqdn(reg, "ex-apex"), "example.net")
        reg["hosts"]["ex-apex"]["name"] = "a.b"
        self.assertEqual(render.fqdn(reg, "ex-apex"), "a.b.example.net")
        reg["hosts"]["router"]["name"] = "llm"
        self.assertEqual(render.fqdn(reg, "router"), "llm.chifor.me")

    def test_a_zoned_host_is_valid(self):
        self.assertEqual(render.validate(zoned(raw())), [])
        self.assertEqual(render.validate(zoned(raw(), hid="ex-auth", name="auth")), [])

    def test_zone_and_name_are_checked(self):
        self.assert_rejected(zoned(raw(), zone="nope.net") | {"zones": raw()["zones"]}, "is not in zones")
        for bad in ("", "Auth", "-a", "a..b", "a_b", 5):
            self.assert_rejected(zoned(raw(), name=bad), "@ (the zone apex) or dot-separated DNS labels")

    def test_resolved_names_are_unique(self):
        reg = raw()
        reg["hosts"]["llm"] = copy.deepcopy(reg["hosts"]["router"])
        reg["hosts"]["llm"]["name"] = "router"
        self.assert_rejected(reg, "router.chifor.me is also hosts.router")
        reg = zoned(zoned(raw()), hid="ex-two")  # two hosts at the same apex
        self.assert_rejected(reg, "example.net is also hosts.ex-apex")
        reg = raw()
        reg["hosts"]["router"].update(zone="chifor.me", name="relay")
        self.assert_rejected(reg, "relay.chifor.me is also hosts.")

    def test_no_host_at_the_direct_target(self):
        reg = raw()
        reg["hosts"]["router"]["name"] = "@"
        self.assert_rejected(reg, "is the direct_target")

    def test_zones_shape(self):
        z = lambda d, c="c": {"cert_dir": d, "certificate": c}  # noqa: E731
        for zones, fragment in (({}, "a non-empty mapping"),
                                ({"example.net": z("/c")}, "the default zone 'chifor.me' is not in zones"),
                                ({"chifor.me": z("/certs"), "example.net": z("/certs", "c2")}, "the same cert_dir"),
                                ({"chifor.me": z("/certs"), "example.net": z("/c2")}, "the same certificate"),
                                ({"chifor.me": z("certs")}, "an absolute path"),
                                ({"chifor.me": z("/certs", "Edge_Wildcard")}, "cert-manager Certificate"),
                                ({"chifor.me": dict(z("/certs"), x=1)}, "exactly {cert_dir, certificate}"),
                                ({"chifor.me": {"cert_dir": "/certs"}}, "exactly {cert_dir, certificate}"),
                                ({"chifor.me": z("/certs"), "localhost": z("/c", "c2")}, "not a DNS zone name")):
            reg = raw()
            reg["zones"] = zones
            self.assert_rejected(reg, fragment)

    def test_direct_target_is_a_zone_apex(self):
        reg = raw()
        reg["direct_target"] = "edge.chifor.me"
        self.assert_rejected(reg, "direct_target")

    def test_publish_false_is_refused_unless_pinned_to_the_tunnel(self):
        for edge in ("direct", "default", None):
            reg = zoned(raw(), publish=False)
            if edge is None:
                reg["hosts"]["ex-apex"].pop("edge")
            else:
                reg["hosts"]["ex-apex"]["edge"] = edge
            self.assert_rejected(reg, "publish: false needs edge: tunnel")
        reg = raw()
        reg["hosts"]["router"]["publish"] = False  # edge: default
        self.assert_rejected(reg, "publish: false needs edge: tunnel")
        self.assertEqual(render.validate(zoned(raw(), publish=False)), [])
        self.assert_rejected(zoned(raw(), publish="no"), "publish: must be a bool")

    def test_tunnel_only_names_refuse_every_other_edge(self):
        def moved(hid):
            # the rule follows the name, not the id: the same host under another id
            reg = raw()
            reg["hosts"]["renamed-id"] = reg["hosts"].pop(hid)
            return reg
        for hid, fqdn_name in (("specpulse-ai", "specpulse.ai"), ("specpulse-ai-auth", "auth.specpulse.ai")):
            self.assertEqual(render.fqdn(committed(), hid), fqdn_name)
            for change in ({"edge": "direct"}, {"edge": "default"}, {"exposure": "private"}, {}):
                reg = moved(hid)
                h = reg["hosts"]["renamed-id"]
                h.update(change)
                if change.get("exposure") == "private" or not change:
                    h.pop("edge")
                self.assert_rejected(reg, f"{fqdn_name} is tunnel-only")
                # published or not
                h.pop("publish")
                self.assert_rejected(reg, f"{fqdn_name} is tunnel-only")
            self.assertEqual(render.validate(moved(hid)), [])
            reg = moved(hid)
            reg["hosts"]["renamed-id"].pop("publish")  # phase 4: published, still in the tunnel
            self.assertEqual(render.validate(reg), [])

    def test_cluster_dns_needs_cluster_access(self):
        reg = raw()
        reg["hosts"]["router"]["cluster_access"] = False
        self.assert_rejected(reg, "cluster_dns needs cluster_access: true")
        reg = raw()
        reg["hosts"]["router"]["cluster_dns"] = "yes"
        self.assert_rejected(reg, "cluster_dns: must be a bool")

    def test_route_targets(self):
        reg = raw()
        reg["hosts"]["id"]["routes"][0]["to"] = "404"
        self.assertEqual(render.validate(reg), [])
        for bad in (404, "403", "ftp://x"):
            reg["hosts"]["id"]["routes"][0]["to"] = bad
            self.assert_rejected(reg, 'default, "404" or scheme://host[:port]')

    def test_forwarded_port_is_typed_and_needs_an_upstream(self):
        reg = raw()
        reg["hosts"]["router"]["backend"]["forwarded_port"] = "yes"
        self.assert_rejected(reg, "forwarded_port: must be a bool")
        reg = raw()
        reg["hosts"]["edge-canary"]["backend"]["forwarded_port"] = True
        self.assert_rejected(reg, "forwarded_port: needs an upstream url")

    def test_no_store_is_typed(self):
        reg = raw()
        reg["hosts"]["router"]["backend"]["no_store"] = "yes"
        self.assert_rejected(reg, "no_store: must be a bool")

    def test_smoke_lists(self):
        reg = raw()
        reg["hosts"]["router"]["smoke"] = [{"status": 200}, {"path": "/healthz?x=1", "status": 404}]
        self.assertEqual(render.validate(reg), [])
        for smoke, fragment in (([], "an empty list"),
                                ([{"status": 200}, {"path": "/", "status": 404}], "one outcome per path"),
                                ([{"path": "healthz", "status": 404}], "is not an origin-form path"),
                                ([{"path": "/a b", "status": 404}], "is not an origin-form path"),
                                ([{"path": "/", "status": "404"}], "statuses must be integers"),
                                ([{"path": "/"}], "status or status_any")):
            reg["hosts"]["router"]["smoke"] = smoke
            self.assert_rejected(reg, fragment)


HEX = "0123456789abcdef" * 2  # a customer realm's 32 hex digits
SP_APP_HEALTH = ["/healthz", "/healthz/", "/HEALTHZ", "/Healthz/live", "/healthz/x/y"]
SP_APP_ROUTES = ["/", "/login", "/signup", "/auth/go", "/auth/ready", "/auth/start", "/auth/callback", "/logout",
                 "/theme.css", "/static/app.js", "/sets/k1", "/changes", "/contributors", "/iterations",
                 "/validation/x", "/runs/r1", "/settings/a", "/preferences/theme", "/api/v1/commands/logout",
                 "/api/v1/x", "/ui/assets/a.js", "/modules/m.js", "/plugins", "/extensions/slug",
                 "/healthzx", "/x/healthz", "/healthz.json"]
SP_AUTH_ALLOWED = [f"/realms/{r}/{p}" for r in ("sp-login", f"sp-{HEX}") for p in (
    ".well-known/openid-configuration", "protocol/openid-connect/auth", "protocol/openid-connect/token",
    "protocol/openid-connect/certs", "protocol/openid-connect/userinfo", "protocol/openid-connect/logout",
    "protocol/openid-connect/logout/logout-confirm", "login-actions/authenticate", "login-actions/first-broker-login",
    "login-actions/required-action", "broker/after-first-broker-login")] + [
    "/realms/sp-login/broker/google/login", "/realms/sp-login/broker/google/endpoint",
    f"/realms/sp-{HEX}/broker/central/login", f"/realms/sp-{HEX}/broker/central/endpoint",
    f"/realms/sp-{HEX}/broker/central/endpoint/logout_response", "/resources/abc12/login/keycloak.v2/css/styles.css"]
SP_AUTH_REFUSED = [
    "/", "/realms/master/.well-known/openid-configuration", "/realms/master/protocol/openid-connect/auth",
    "/realms/master/", "/admin/master/console/", "/admin/realms/sp-login", "/admin/", "/realms/sp-login/account",
    "/realms/sp-login/account/", f"/realms/sp-{HEX}/account", "/realms/sp-login",
    "/realms/sp-login/protocol/openid-connect/token/introspect", "/realms/sp-login/protocol/openid-connect/revoke",
    "/realms/sp-login/protocol/openid-connect/auth/device", "/realms/sp-login/protocol/openid-connect/login-status-iframe.html",
    "/realms/sp-login/protocol/saml", "/realms/sp-login/clients-registrations/openid-connect",
    "/realms/sp-login/.well-known/openid-configuration/", "/realms/sp-login/.well-known/uma2-configuration",
    "/realms/sp-login/broker/central/login", f"/realms/sp-{HEX}/broker/google/login",
    "/realms/sp-login/broker/google/link", f"/realms/sp-{HEX}/broker/central/endpoint/x",
    "/realms/sp-login/broker/after-post-broker-login", "/realms/sp-login/login-actions/",
    "/realms/sp-login/login-actions/authenticate/x", f"/realms/sp-{HEX.upper()}/.well-known/openid-configuration",
    f"/realms/sp-{HEX[:31]}/.well-known/openid-configuration", f"/realms/sp-{HEX}0/.well-known/openid-configuration",
    "/realms/sp-loginx/.well-known/openid-configuration", "/realms/xsp-login/.well-known/openid-configuration",
    "/REALMS/sp-login/.well-known/openid-configuration", "/realms/sp-login/.well-known/openid-configurationx",
    "/health", "/health/ready", "/metrics", "/q/health", "/q/metrics", "/js/keycloak.js", "/robots.txt",
    "/realms/sp-login/protocol/openid-connect/logout/backchannel-logout"]
# raw request targets uri_guard refuses before any route (the dot segments and encoded separators)
SP_GUARDED = ["/./healthz", "/x/../healthz", "/healthz;x", "/healthz%2f", "/%2e/healthz",
              "/realms/sp-login/../master/.well-known/openid-configuration",
              "/realms/sp-login/%2e%2e/master/.well-known/openid-configuration",
              "/realms/sp-login/%2E%2E/master/", "/realms/sp-login%2f..%2fmaster/", "/realms/sp-login;x/",
              "/realms/sp-login/%252e%252e/master/", "/resources/..%5cadmin", "/resources/%2e%2e/admin/"]


SANDBOX = "sandbox-c1-apps"
# Workbricks rule 12: on an App host, worker-src resolves to 'none' on every answer, the edge's own included
APP_POLICY = '"default-src \'none\'"'


def apps(reg, hid="ex-apps", name="app1.c1", **fields):
    """`reg` with another private host in zone sandbox.chifor.me (a copy of the committed wildcard host, renamed)."""
    h = copy.deepcopy(reg["hosts"][SANDBOX])
    h.update(name=name, **fields)
    reg["hosts"][hid] = h
    return reg


class Wildcards(unittest.TestCase):
    """*.c1.sandbox.chifor.me: a wildcard record name (one label in place of the `*`), only on a private, unpublished
    host outside the default zone, never covering another host; its zone nests in chifor.me; every host there strips
    cookies both ways (Workbricks decision 0012)."""

    def assert_rejected(self, reg, fragment):
        errors = render.validate(reg)
        self.assertTrue(any(fragment in e for e in errors), f"expected {fragment!r} in {errors}")

    def test_the_committed_host(self):
        reg = committed()
        h = reg["hosts"][SANDBOX]
        self.assertEqual(render.fqdn(reg, SANDBOX), "*.c1.sandbox.chifor.me")
        self.assertEqual(render.probe_name(reg, SANDBOX), "edge-smoke.c1.sandbox.chifor.me")
        self.assertTrue(render.is_wildcard(reg, SANDBOX))
        self.assertEqual(render.probe_name(reg, "router"), "router.chifor.me")
        self.assertFalse(render.is_wildcard(reg, "router"))
        self.assertEqual((h["exposure"], h["publish"], h["auth"], h["access_gated"], h["lan_dns"]),
                         ("private", False, "native", False, True))
        self.assertEqual(h["backend"], {"url": "http://sandbox-router.workbricks-c1.svc.cluster.local:8080",
                                        "strip_cookies": True})
        self.assertEqual(render.effective_mode(reg, SANDBOX), "private")
        self.assertEqual(reg["zones"]["sandbox.chifor.me"], {"cert_dir": "/certs-sandbox-c1", "certificate": "sandbox-c1"})

    def test_wildcard_names(self):
        reg = raw()
        reg["hosts"][SANDBOX]["name"] = "*"
        self.assertEqual(render.validate(reg), [])
        self.assertEqual(render.fqdn(reg, SANDBOX), "*.sandbox.chifor.me")
        reg["hosts"][SANDBOX]["name"] = "*.a.b-c"
        self.assertEqual(render.validate(reg), [])
        for bad in ("**", "*a", "a.*", "*.", "*.*", "a*.b", "*.-a", "*..a", "*.A", " *"):
            reg = raw()
            reg["hosts"][SANDBOX]["name"] = bad
            self.assert_rejected(reg, "@ (the zone apex) or dot-separated DNS labels")

    def test_only_on_a_private_unpublished_host_outside_the_default_zone(self):
        # public (pinned to the tunnel, unpublished: otherwise valid), with or without its own gate
        reg = raw()
        reg["hosts"][SANDBOX].update(exposure="public", edge="tunnel")
        self.assert_rejected(reg, "a wildcard name is only for a private host")
        # published, explicitly or by default: a public record would resolve every name under it
        for publish in (True, None):
            reg = raw()
            if publish is None:
                reg["hosts"][SANDBOX].pop("publish")
            else:
                reg["hosts"][SANDBOX]["publish"] = publish
            self.assert_rejected(reg, "a wildcard host needs publish: false")
        # the default zone: its site is the catch-all and *.chifor.me cannot cover a wildcard below it
        reg = raw()
        h = reg["hosts"][SANDBOX]
        h.pop("zone")
        h["backend"].pop("strip_cookies")
        h["name"] = "*.apps"
        self.assert_rejected(reg, "a wildcard host may not be in the default zone chifor.me")
        # an explicit name in the zone is fine (not a wildcard rule), and the committed one is valid
        self.assertEqual(render.validate(apps(raw(), name="c1")), [])
        self.assertEqual(render.validate(raw()), [])

    def test_a_wildcard_never_shadows_another_host(self):
        # one label under it, in its own zone or (named through the parent) in chifor.me: refused, never ordered
        self.assert_rejected(apps(raw()), "app1.c1.sandbox.chifor.me is covered by the wildcard hosts.sandbox-c1-apps")
        reg = raw()
        reg["hosts"]["ex-parent"] = copy.deepcopy(reg["hosts"]["specpulse"]) | {"name": "app2.c1.sandbox"}
        self.assert_rejected(reg, "app2.c1.sandbox.chifor.me is covered by the wildcard")
        # two wildcards on one name: one host per name
        self.assert_rejected(apps(raw(), name="*.c1"), "*.c1.sandbox.chifor.me is also hosts.")
        # names it does not match: its own base and two labels down
        self.assertEqual(render.validate(apps(raw(), name="c1")), [])
        self.assertEqual(render.validate(apps(raw(), name="a.b.c1")), [])
        self.assertEqual(render.validate(apps(raw(), name="*.c2")), [])  # another cell's wildcard
        for wild, name, want in (("*.c1.x", "a.c1.x", True), ("*.c1.x", "a-1.c1.x", True), ("*.c1.x", "a.b.c1.x", False),
                                 ("*.c1.x", "c1.x", False), ("*.c1.x", "*.c1.x", False), ("*.c1.x", "a.c2.x", False),
                                 ("*.x", "c1.x", True), ("*.x", "a.c1.x", False)):
            self.assertEqual(render.covered(wild, name), want, (wild, name))

    def test_a_zone_nests_and_each_name_belongs_to_its_most_specific_zone(self):
        reg = raw()
        self.assertEqual(render.validate(reg), [])
        self.assertTrue("sandbox.chifor.me".endswith("." + reg["zone"]))  # nested in the default zone
        # a chifor.me host whose name falls inside sandbox.chifor.me: refused (its site and certificate would be wrong)
        for name in ("x.sandbox", "sandbox"):
            reg = raw()
            reg["hosts"]["ex-parent"] = copy.deepcopy(reg["hosts"]["specpulse"]) | {"name": name}
            self.assert_rejected(reg, "is inside zone sandbox.chifor.me, a more specific registry zone")
        # the same name given the inner zone is fine
        reg = apps(raw(), name="c1")
        self.assertEqual(render.fqdn(reg, "ex-apps"), "c1.sandbox.chifor.me")
        self.assertEqual(render.validate(reg), [])

    def test_strip_cookies(self):
        # required for every name under sandbox.chifor.me: the wildcard, and any explicit host there
        reg = raw()
        reg["hosts"][SANDBOX]["backend"].pop("strip_cookies")
        self.assert_rejected(reg, "*.c1.sandbox.chifor.me is under sandbox.chifor.me, so it needs backend strip_cookies: true")
        reg = raw()
        reg["hosts"][SANDBOX]["backend"]["strip_cookies"] = False
        self.assert_rejected(reg, "is under sandbox.chifor.me, so it needs backend strip_cookies: true")
        reg = apps(raw(), name="c1")
        reg["hosts"]["ex-apps"]["backend"] = {"url": "http://x.svc:80"}
        self.assert_rejected(reg, "hosts.ex-apps: c1.sandbox.chifor.me is under sandbox.chifor.me, so it needs backend")
        # typed, and only with an upstream
        reg = raw()
        reg["hosts"][SANDBOX]["backend"]["strip_cookies"] = "yes"
        self.assert_rejected(reg, "backend.strip_cookies: must be a bool")
        reg = raw()
        reg["hosts"]["edge-canary"]["backend"]["strip_cookies"] = True
        self.assert_rejected(reg, "hosts.edge-canary.backend.strip_cookies: needs an upstream url")
        # allowed elsewhere (any host may opt in), never forced there
        reg = raw()
        reg["hosts"]["router"]["backend"]["strip_cookies"] = True
        self.assertEqual(render.validate(reg), [])
        self.assertEqual(render.COOKIELESS_DOMAINS, {"sandbox.chifor.me"})

    def test_a_deeper_zone_cannot_step_around_the_cookie_rule(self):
        # the rule follows the resolved name, not the zone: a zone nested under sandbox.chifor.me (c2.sandbox.chifor.me,
        # another cell) is held to it too, and so is a host at the domain itself
        for zone, name in (("c2.sandbox.chifor.me", "app"), ("c2.sandbox.chifor.me", "*"), ("sandbox.chifor.me", "@")):
            reg = raw()
            reg["zones"]["c2.sandbox.chifor.me"] = {"cert_dir": "/certs-sandbox-c2", "certificate": "sandbox-c2"}
            apps(reg, name=name, zone=zone)
            self.assertEqual(render.validate(reg), [], (zone, name))  # with strip_cookies, private, unpublished
            reg["hosts"]["ex-apps"]["backend"] = {"url": "http://x.svc:80"}
            self.assert_rejected(reg, "is under sandbox.chifor.me, so it needs backend strip_cookies: true")

    def test_names_under_the_apps_domain_stay_private_and_unpublished(self):
        # the Apps share chifor.me's registrable domain with the admin services (the standard's accepted risks), so
        # nothing under sandbox.chifor.me is served beyond the LAN admin tier, wildcard or not
        for change in ({"publish": True}, {"exposure": "public", "edge": "tunnel"}):
            reg = apps(raw(), name="c1")
            reg["hosts"]["ex-apps"].update(change)
            self.assert_rejected(reg, "c1.sandbox.chifor.me is under sandbox.chifor.me, so it must be private with "
                                      "publish: false")
        reg = apps(raw(), name="c1")
        reg["hosts"]["ex-apps"].pop("publish")
        self.assert_rejected(reg, "so it must be private with publish: false")
        self.assertEqual(render.validate(apps(raw(), name="c1")), [])

    def test_rendered_site(self):
        reg = committed()
        text, site = render.render(reg), render.render_sites(reg)["site-sandbox-c1.caddy"]
        # its own site on the apps listener (:8444, the Apps VIP's :443), by SNI, from the staged pair; one label
        # (Caddy's host matcher and site address); never on the direct listener (:8443, the VIP's :443)
        self.assertIn("\nhttps://*.c1.sandbox.chifor.me:8444 {\n\ttls /certs-staged/sandbox-c1.pem "
                      "/certs-staged/sandbox-c1.pem\n", site)
        self.assertIn("\t@h_sandbox_c1_apps host *.c1.sandbox.chifor.me\n", site)
        self.assertNotIn("https://*.c1.sandbox.chifor.me:8443", text + site)
        self.assertNotIn("https://*.c1.sandbox.chifor.me:8444", text)
        self.assertNotIn("/certs-sandbox-c1", text + site)
        base = [ln for ln in text.splitlines() if ln.startswith(render.BASE_NAMES_MARK)][0]
        self.assertNotIn("sandbox", base)
        # the host's deferred Set-Cookie and Clear-Site-Data removals first (they cover a 101, which header_down does
        # not) and its default policy, the admin tier only, then the router, with both cookie removals inside its
        # reverse_proxy block
        block = site[site.index("handle @h_sandbox_c1_apps {"):]
        block = block[:block.index("\n\t\t}\n")]
        self.assertEqual(block.split("\n")[1:9], [
            "\t\t\troute {", "\t\t\t\theader -Set-Cookie", "\t\t\t\theader -Clear-Site-Data",
            f"\t\t\t\theader ?Content-Security-Policy {APP_POLICY}", "\t\t\t\trespond @not_admin 403",
            "\t\t\t\treverse_proxy http://sandbox-router.workbricks-c1.svc.cluster.local:8080 {",
            "\t\t\t\t\timport edge_upstream", "\t\t\t\t\theader_up -Cookie"])
        self.assertIn("\t\t\t\t\theader_down -Set-Cookie\n", block)
        self.assertEqual(block.count("reverse_proxy"), 1)
        # never on the tunnel listener (private, unpublished): an unknown host there; the redirect listener knows it
        tunnel = text[text.index("http://:8080 {"):]
        tunnel = tunnel[:tunnel.index("\n}\n")]
        self.assertNotIn("sandbox", tunnel)
        redirect = text[text.index("http://:8081 {"):]
        self.assertIn("*.c1.sandbox.chifor.me", redirect[:redirect.index("\n}\n")])
        # no other host strips cookies: the sign-in hosts must keep theirs
        full = render.render_all(reg)
        self.assertEqual(full.count("header_up -Cookie"), 1)
        self.assertEqual(full.count("header_down -Set-Cookie"), 1)
        self.assertEqual(full.count("header -Set-Cookie"), 1)
        self.assertEqual(full.count("Clear-Site-Data"), 1)

    def test_strip_cookies_on_every_proxy_of_the_host(self):
        reg = committed()
        reg["hosts"]["trueswarm"]["backend"]["strip_cookies"] = True  # a route to another upstream keeps the rule
        body = "\n".join(render._host_body(reg, "trueswarm", "direct", None))
        self.assertEqual(body.count("reverse_proxy"), 2)
        self.assertEqual(body.count("header_up -Cookie"), 2)
        self.assertEqual(body.count("header_down -Set-Cookie"), 2)
        self.assertEqual(body.count("header -Set-Cookie"), 1)  # once for the host, before its routes
        # once for the host too: a deferred deletion covers every answer of its routes, whichever upstream sent it
        self.assertEqual(body.count("header -Clear-Site-Data"), 1)
        plain = "\n".join(render._host_body(committed(), "trueswarm", "direct", None))
        self.assertNotIn("Cookie", plain)
        self.assertNotIn("Clear-Site-Data", plain)

    def test_no_record_and_no_lan_hosts_entry(self):
        reg = committed()
        for default in ("tunnel", "direct"):
            for force in (False, True):
                reg["edge_default"], reg["force_tunnel"] = default, force
                self.assertNotIn(SANDBOX, render.dns_records(reg))
        doc = json.loads(render.render_lan_hosts(committed()))
        self.assertFalse([h for h in doc["hosts"] + doc["cluster_hosts"] + doc["cluster_access_hosts"] if "sandbox" in h])

    def test_the_reloader_keeps_a_wildcard_site_name_literal(self):
        # names_ok splits a site's names with pathname expansion off, so *.c1.sandbox.chifor.me never becomes a file
        # list; scoped to that function (set -f, then set +f before it returns), the rest of the script unchanged
        sh = (ROOT / "kubernetes/apps/apps/edge/proxy/cert-reloader.sh").read_text(encoding="utf-8")
        body = sh[sh.index("names_ok() {"):]
        body = body[:body.index("\n}\n")]
        loops = [i for i in range(len(body)) if body.startswith("for n in $names", i)]
        self.assertEqual(len(loops), 2)
        self.assertLess(body.index("\tset -f\n"), loops[0])
        self.assertGreater(body.index("\tset +f\n"), loops[-1])
        self.assertNotIn("return", body[body.index("\tset -f\n"):body.index("\tset +f\n")])
        self.assertEqual(sh.count("set -f"), 1)
        self.assertIn("\nset -u\n", sh)

    def test_every_answer_of_an_app_host_carries_a_policy(self):
        # Workbricks rule 12: a policy-less document of an App's origin lets App script register a root-scoped service
        # worker through a sibling frame, so every answer there carries one, whoever wrote it
        reg = committed()
        text, site = render.render(reg), render.render_sites(reg)["site-sandbox-c1.caddy"]
        # in the host's route, ahead of the edge's 403 and the router: deferred and set only when the answer has none,
        # so the router's own policy is kept
        lines = site[site.index("handle @h_sandbox_c1_apps {"):].split("\n")
        self.assertLess(lines.index(f"\t\t\t\theader ?Content-Security-Policy {APP_POLICY}"),
                        lines.index("\t\t\t\trespond @not_admin 403"))
        # a failed request (the router down) skips the route's header ops: the site's error route answers it with the
        # error's status, the policy and no Server, after logging the failure as the base site does
        errors = site[site.index("\thandle_errors {\n"):]
        errors = errors[:errors.index("\n\t}\n")]
        self.assertTrue(errors.endswith("\n".join([
            "\t\t\tlog_append upstream_target {http.reverse_proxy.upstream.hostport}", "\t\t\theader -Server",
            f"\t\t\theader Content-Security-Policy {APP_POLICY}", '\t\t\trespond "{err.status_code}"', "\t\t}"])),
            errors)
        self.assertIn("\t\t\tmap {err.message} {edge_failure} {\n", errors)
        # the site's own fallback, and the catch-all's, which answers the zone's names until their pair is active
        fallback = (f"\t\thandle {{\n\t\t\theader Content-Security-Policy {APP_POLICY}\n\t\t\trespond 404\n"
                    "\t\t}\n\t}\n}\n")
        self.assertIn(fallback, site)
        catch_all = text[text.index("\nhttps://:8443 {\n"):]
        self.assertIn(fallback, catch_all[:catch_all.index("\n}\n") + 3])
        # the redirect listener: its first handler, ahead of its 404, 403 and 308, on the App hosts only
        redirect = text[text.index("http://:8081 {"):]
        redirect = redirect[:redirect.index("\n}\n")]
        self.assertIn("\n\t@app_hosts host *.c1.sandbox.chifor.me\n", redirect)
        self.assertIn(f"\n\troute {{\n\t\theader @app_hosts Content-Security-Policy {APP_POLICY}\n"
                      "\t\trespond @unknown_host 404\n", redirect)
        # no other host gets the default or an error route for every status
        full = render.render_all(reg)
        self.assertEqual(full.count("header ?Content-Security-Policy"), 1)
        self.assertEqual(full.count("\thandle_errors {\n"), 1)
        self.assertEqual(full.count("@app_hosts"), 2)

    def test_app_hosts_have_sites_of_their_own(self):
        # the edge's answers on an App host follow from its site (the error route for every status), so an App host
        # needs a zone at or under the apps domain: never in a site beside other hosts, the catch-all included
        reg = raw()
        h = reg["hosts"].pop(SANDBOX)
        del reg["zones"]["sandbox.chifor.me"]
        h.pop("zone")
        h["name"] = "app1.c1.sandbox"
        reg["hosts"]["ex-apps"] = h
        self.assert_rejected(reg, "hosts.ex-apps: app1.c1.sandbox.chifor.me is under sandbox.chifor.me, so its zone "
                                  "must be too")
        # nor an outage page: its error route is the site's, for every status
        self.assert_rejected(apps(raw(), name="c1", unavailable_page="specpulse"),
                             "hosts.ex-apps: c1.sandbox.chifor.me is under sandbox.chifor.me, so it has no "
                             "unavailable_page")
        self.assertEqual(render.validate(apps(raw(), name="c1")), [])
        # and the renderer refuses a site that mixes them, whatever validated it
        with self.assertRaisesRegex(render.RegistryError, "mixes App hosts"):
            render._direct_site(committed(), "https://:8443", ("a", "b"), ["router", SANDBOX], [], [], None)

    def test_smoke_probes_the_concrete_name(self):
        src = (ROOT / "scripts/edge/smoke.py").read_text(encoding="utf-8")
        self.assertIn("fqdn = render.probe_name(reg, name)", src)
        self.assertEqual(committed()["hosts"][SANDBOX]["smoke"], {"status_any": [404, 502]})


PROXY = ROOT / "kubernetes/apps/apps/edge/proxy"
APPS_VIP = "192.168.0.53"


def manifests(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def servers_block(text, port):
    start = text.index(f"\n\tservers :{port} {{\n")
    return text[start + 1:text.index("\n\t}\n", start) + 4]


class AppsListener(unittest.TestCase):
    """The App hosts' listener of their own (ADR 0040, amendment 2026-12-26): every App zone's site on :8444, the Apps
    VIP's :443, with 1 MiB request heads (Workbricks decision 0012, the cookie bomb), LAN only; the direct listener
    :8443 (the VIP's :443, which the WAN forward reaches) keeps its 64 KB cap, its catch-all and its Authelia sites."""

    def setUp(self):
        self.reg = committed()
        self.text = render.render(self.reg)
        self.sites = render.render_sites(self.reg)

    def test_the_apps_server_reads_heads_up_to_one_mib(self):
        self.assertEqual(servers_block(self.text, 8444), "\n".join([
            "\tservers :8444 {", "\t\tname apps", "\t\tprotocols h1 h2", "\t\ttimeouts {", "\t\t\tread_header 10s",
            "\t\t\tidle 5m", "\t\t}", "\t\tmax_header_size 1MiB", "\t}", ""]))
        direct = servers_block(self.text, 8443)
        self.assertIn("\t\tname direct\n", direct)
        self.assertTrue(direct.endswith("\t\tmax_header_size 64KB\n\t}\n"), direct)
        self.assertEqual(self.text.count("max_header_size 1MiB"), 1)

    def test_app_zones_listen_on_the_apps_port_and_only_they(self):
        for fname, site in self.sites.items():
            zone = next(z for z, v in self.reg["zones"].items() if f"site-{v['certificate']}.caddy" == fname)
            names = [n for n in self.reg["hosts"] if render.zone_of(self.reg, n) == zone]
            app = all(render.app_host(self.reg, n) for n in names)
            self.assertEqual(app, any(render.app_host(self.reg, n) for n in names), fname)
            want = render.APPS_PORT if app else render.DIRECT_PORT
            self.assertEqual(render.zone_port(self.reg, zone), want, zone)
            line = next(ln for ln in site.splitlines() if ln.startswith("https://"))
            self.assertEqual({a.strip().rsplit(":", 1)[1] for a in line[:-2].split(",")}, {str(want)}, fname)
        self.assertEqual((render.DIRECT_PORT, render.APPS_PORT), (8443, 8444))
        self.assertIn("https://*.c1.sandbox.chifor.me:8444 {", self.sites["site-sandbox-c1.caddy"])
        self.assertNotIn(":8444", self.sites["site-specpulse-ai.caddy"])

    def test_the_apps_catch_all_answers_every_other_name_with_the_policy(self):
        # the :8444 server exists whether or not an App zone's pair is staged: its catch-all, on the base pair, answers
        # 404 with the policy, and never proxies or asks Authelia
        start = self.text.index("\nhttps://:8444 {\n")
        block = self.text[start + 1:self.text.index("\n}\n", start) + 2]
        self.assertTrue(block.startswith("https://:8444 {\n\ttls /certs/tls.crt /certs/tls.key\n\timport edge_log\n"),
                        block)
        self.assertIn(f"\troute {{\n\t\theader -Server\n\t\theader Content-Security-Policy {APP_POLICY}\n"
                      "\t\trespond 404\n\t}\n", block)
        for word in ("reverse_proxy", "forward_auth", "edge_authelia", "handle @h_"):
            self.assertNotIn(word, block)
        self.assertEqual(self.text.count("\nhttps://:8444 {\n"), 1)
        # it comes before the import of the staged sites, as the :8443 catch-all does
        self.assertLess(start, self.text.index(render.SITE_IMPORT))

    def test_a_site_on_the_wrong_listener_is_refused(self):
        with self.assertRaisesRegex(render.RegistryError, "App hosts listen on :8444"):
            render._direct_site(self.reg, "https://*.c1.sandbox.chifor.me:8443", ("a", "b"), [SANDBOX], [], [], None)
        with self.assertRaisesRegex(render.RegistryError, "only App hosts listen on :8444"):
            render._direct_site(self.reg, "https://router.chifor.me:8444", ("a", "b"), ["router"], [], [], None)
        with self.assertRaisesRegex(render.RegistryError, "only App hosts listen on :8444"):
            render._direct_site(self.reg, "https://:8444", ("a", "b"), ["router"], [], [], None)

    def test_the_app_hosts_keep_their_source_tiers(self):
        # today's trusted_sources on the new listener: the same LAN and admin tiers as every :8443 site
        site = self.sites["site-sandbox-c1.caddy"]
        base = self.text[self.text.index("\nhttps://:8443 {\n"):]
        for matcher in ("\t@not_lan not remote_ip ", "\t@not_admin not remote_ip "):
            line = next(ln for ln in base.splitlines() if ln.startswith(matcher))
            self.assertIn("\n" + line + "\n", site)
        self.assertIn("\t\t\t\trespond @not_admin 403\n", site)

    def test_the_apps_vip(self):
        self.assertEqual(self.reg["apps_vip"], APPS_VIP)
        self.assertEqual(self.reg["vip"], "192.168.0.51")
        reg = raw()
        del reg["apps_vip"]
        self.assertIn("registry: missing key 'apps_vip'", render.validate(reg))
        for bad, fragment in (("192.168.0.51", "apps_vip: must not be the vip"), ("nope", "is not an address"),
                              ("2001:db8::53", "apps_vip: an IPv4 address")):
            reg = raw()
            reg["apps_vip"] = bad
            errors = render.validate(reg)
            self.assertTrue(any(fragment in e for e in errors), (bad, errors))

    def test_an_app_host_is_never_pinned_to_the_vip(self):
        # lan-hosts.json pins its names to the VIP (.51), whose :443 serves no App: an App host is never listed there,
        # a wildcard or not
        reg = apps(committed(), name="c1")
        self.assertEqual(render.validate(reg), [])
        doc = json.loads(render.render_lan_hosts(reg))
        self.assertTrue(reg["hosts"]["ex-apps"]["lan_dns"])
        self.assertNotIn("c1.sandbox.chifor.me", doc["hosts"])
        self.assertFalse([h for h in doc["hosts"] if h.endswith(".sandbox.chifor.me")])


class AppsVipCluster(unittest.TestCase):
    """The cluster half of the Apps VIP: MetalLB's edge pool holds it and announces it with the VIP, one LoadBalancer
    Service maps its 443 to the apps listener, and only the LAN tier may connect to that listener."""

    def setUp(self):
        self.reg = committed()

    def test_the_edge_pool_holds_both_vips_and_announces_them(self):
        docs = {d["kind"]: d for d in manifests(ROOT / "kubernetes/apps/infrastructure/metallb-config/pool.yaml")}
        pool = docs["IPAddressPool"]
        self.assertEqual(pool["metadata"]["name"], "edge")
        self.assertEqual(pool["spec"]["addresses"], [f"{self.reg['vip']}/32", f"{self.reg['apps_vip']}/32"])
        self.assertIs(pool["spec"]["autoAssign"], False)
        # the L2Advertisement names the pool, not addresses: it announces every address in it, the Apps VIP included
        adv = docs["L2Advertisement"]
        self.assertEqual(adv["spec"]["ipAddressPools"], ["edge"])
        self.assertNotIn("ipAddressPoolSelectors", adv["spec"])

    def test_the_apps_service(self):
        svcs = {d["metadata"]["name"]: d for d in manifests(PROXY / "services.yaml")}
        apps_svc, main = svcs["edge-proxy-apps"], svcs["edge-proxy"]
        self.assertEqual(apps_svc["metadata"]["namespace"], "edge")
        self.assertEqual(apps_svc["metadata"]["annotations"],
                         {"metallb.io/address-pool": "edge", "metallb.io/loadBalancerIPs": self.reg["apps_vip"]})
        self.assertEqual(main["metadata"]["annotations"]["metallb.io/loadBalancerIPs"], self.reg["vip"])
        for svc in (apps_svc, main):
            spec = svc["spec"]
            self.assertEqual((spec["type"], spec["loadBalancerClass"], spec["externalTrafficPolicy"],
                              spec["allocateLoadBalancerNodePorts"]),
                             ("LoadBalancer", "metallb.io/metallb", "Local", False))
            self.assertEqual(spec["selector"], {"app.kubernetes.io/name": "edge-proxy"})
        self.assertEqual([(p["port"], p["targetPort"]) for p in apps_svc["spec"]["ports"]], [(443, "apps"), (80, "redirect")])
        self.assertEqual([(p["port"], p["targetPort"]) for p in main["spec"]["ports"]], [(443, "direct"), (80, "redirect")])
        # no other Service takes either address
        lb = [s["metadata"]["name"] for s in svcs.values() if s["spec"].get("type") == "LoadBalancer"]
        self.assertEqual(sorted(lb), ["edge-proxy", "edge-proxy-apps"])
        ds = manifests(PROXY / "daemonset.yaml")[0]
        caddy = next(c for c in ds["spec"]["template"]["spec"]["containers"] if c["name"] == "caddy")
        ports = {p["name"]: p["containerPort"] for p in caddy["ports"]}
        self.assertEqual((ports["direct"], ports["apps"]), (render.DIRECT_PORT, render.APPS_PORT))

    def test_only_the_lan_tier_reaches_the_apps_listener(self):
        # exactly one ingress rule names 8444: from the LAN tier's ipBlocks (trusted_sources.allow, each without the
        # excluded sources inside it: the gateway's NAT-loopback address among them), no pod or namespace selector, so
        # no pod CIDR; the open rule (8443, 8081) does not name it
        pol = manifests(PROXY / "networkpolicy.yaml")[0]
        rules = [r for r in pol["spec"]["ingress"] if any(p["port"] == 8444 for p in r["ports"])]
        self.assertEqual(len(rules), 1, rules)
        rule = rules[0]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 8444}])
        ts = self.reg["trusted_sources"]
        excl = [ipaddress.ip_network(c) for c in ts["exclude"]]
        want = []
        for c in ts["allow"]:
            net = ipaddress.ip_network(c)
            block = {"cidr": c}
            inside = [str(e) for e in excl if e.subnet_of(net)]
            if inside:
                block["except"] = inside
            want.append({"ipBlock": block})
        self.assertEqual(rule["from"], want)
        self.assertIn({"ipBlock": {"cidr": "192.168.0.0/23", "except": want[0]["ipBlock"]["except"]}}, rule["from"])
        self.assertIn("192.168.0.1/32", want[0]["ipBlock"]["except"])
        for peer in rule["from"]:
            self.assertEqual(set(peer), {"ipBlock"})
            self.assertFalse(ipaddress.ip_network(peer["ipBlock"]["cidr"]).overlaps(ipaddress.ip_network("10.244.0.0/16")))
        open_rule = [r for r in pol["spec"]["ingress"] if "from" not in r]
        self.assertEqual(len(open_rule), 1)
        self.assertEqual(sorted(p["port"] for p in open_rule[0]["ports"]), [8081, 8443])


class SpecpulseHosts(unittest.TestCase):
    """specpulse.ai and auth.specpulse.ai (plans/2026-12-14-specpulse-hosted-signin.md, phases 3 and 4): published
    in the tunnel, the app's health endpoint refused, Keycloak behind an anchored allowlist."""

    def setUp(self):
        self.reg = committed()

    def route(self, hid, path):
        """The `to` of the first route matching the decoded path, else routes_default (Caddy's handle order)."""
        h = self.reg["hosts"][hid]
        for r in h["routes"]:
            if re.search(r["match"]["path_regexp"], path):
                return r["to"]
        return "404" if h["routes_default"] == "404" else "default"

    def test_the_staged_shape(self):
        for hid, fq, url in (("specpulse-ai", "specpulse.ai", "http://specpulse-hosted.specpulse-hosted.svc.cluster.local:8000"),
                             ("specpulse-ai-auth", "auth.specpulse.ai", "http://identity.specpulse-hosted.svc.cluster.local:8080")):
            h = self.reg["hosts"][hid]
            self.assertEqual(render.fqdn(self.reg, hid), fq)
            self.assertEqual({k: h.get(k) for k in ("exposure", "edge", "auth", "access_gated", "cluster_access",
                                                     "cluster_dns", "lan_dns", "publish", "uri_guard")},
                             {"exposure": "public", "edge": "tunnel", "auth": "native", "access_gated": False,
                              "cluster_access": True, "cluster_dns": None, "lan_dns": True, "publish": True,
                              "uri_guard": True}, hid)
            self.assertEqual(h["backend"], {"url": url, "forwarded_port": True, "no_store": True}, hid)
            self.assertNotIn("restricted_paths", h)

    def test_published_only_through_the_tunnel_in_every_switch_position(self):
        for force in (False, True):
            for default in ("tunnel", "direct"):
                reg = committed()
                reg["force_tunnel"], reg["edge_default"] = force, default
                self.assertEqual(render.validate(raw() | {"force_tunnel": force, "edge_default": default}), [])
                recs = render.dns_records(reg)
                for hid, name in (("specpulse-ai", "specpulse.ai"), ("specpulse-ai-auth", "auth.specpulse.ai")):
                    # a proxied CNAME to the tunnel in the zone, never a DNS-only record to the direct target
                    self.assertEqual({k: recs[hid].get(k) for k in ("zone", "fqdn", "mode", "type", "proxied")},
                                     {"zone": "specpulse.ai", "fqdn": name, "mode": "tunnel", "type": "CNAME",
                                      "proxied": True}, (hid, force, default))
                    self.assertEqual(render.effective_mode(reg, hid), "tunnel")
                text = render.render_all(reg)
                start = text.index("http://:8080 {")
                tunnel = text[start:text.index("\n}\n", start)]
                # served on the tunnel listener: each host's own matcher, routing to its own backend
                for matcher, target in (("handle @h_specpulse_ai {",
                                         "reverse_proxy http://specpulse-hosted.specpulse-hosted.svc.cluster.local:8000 {"),
                                        ("handle @h_specpulse_ai_auth {",
                                         "reverse_proxy http://identity.specpulse-hosted.svc.cluster.local:8080 {")):
                    self.assertEqual(tunnel.count(matcher), 1, (matcher, force, default))
                    block = tunnel[tunnel.index(matcher):]
                    block = block[:block.index("\n\t\t}\n")]
                    self.assertIn(target, block, (matcher, force, default))
                    self.assertIn('header >Cache-Control "no-store"', block, (matcher, force, default))
                site = text[text.index("https://specpulse.ai:8443"):]
                site = site[:site.index("\n}\n")]
                self.assertEqual(site.count("respond @not_lan_or_cluster 403"), 2)  # never served to the WAN directly

    def test_cloudflared_routes_them_to_the_tunnel_listener_only(self):
        """Phase 4: each name has exactly one cloudflared rule, with no path, to the proxy's tunnel Service, ahead of the
        catch-all 404. (The connector config revision is bumped with any ingress change: a static ConfigMap rolls no
        connector by itself, cloudflared.yaml.)"""
        ingress = cloudflared_ingress()
        self.assertEqual(ingress[-1], {"service": "http_status:404"})
        for name in ("specpulse.ai", "auth.specpulse.ai"):
            rules = [r for r in ingress if r.get("hostname") == name]
            self.assertEqual(rules, [{"hostname": name, "service": render.TUNNEL_LISTENER}], name)
        self.assertFalse([r for r in ingress if "specpulse.ai" in r.get("hostname", "") and r["hostname"] not in
                          ("specpulse.ai", "auth.specpulse.ai")])
        # the tunnel Service is the proxy's 8080 listener
        svc = next(d for d in yaml.safe_load_all((ROOT / "kubernetes/apps/apps/edge/proxy/services.yaml").read_text(
            encoding="utf-8")) if d and d["metadata"]["name"] == "edge-proxy-tunnel")
        self.assertEqual([p["port"] for p in svc["spec"]["ports"]], [8080])
        # no unpublished name is carried past the proxy (both are published now; the check still runs)
        self.assertEqual(render.connector_route_problems(self.reg, ingress), [])

    def test_the_connector_check_refuses_any_route_to_an_unpublished_name(self):
        reg, ingress = committed(), cloudflared_ingress()
        # a host the connector routes straight to its backend today, unpublished: its route is refused
        reg["hosts"]["router"]["publish"] = False
        problems = render.connector_route_problems(reg, ingress)
        self.assertEqual(len([p for p in problems if "router.chifor.me" in p]), 1, problems)
        self.assertIn("-> http://llm-router-edge.llm-router.svc.cluster.local:80", problems[0])
        # the specpulse.ai names staged unpublished (as in phase 3): an exact route, a wildcard, or a catch-all past
        # the proxy (a backend, the proxy's direct listener, a look-alike of its tunnel Service)
        reg = committed()
        for hid in ("specpulse-ai", "specpulse-ai-auth"):
            reg["hosts"][hid]["publish"] = False
        self.assertEqual(render.validate(reg), [])
        for rule in ({"hostname": "specpulse.ai", "service": "http://specpulse-hosted.specpulse-hosted.svc.cluster.local:8000"},
                     {"hostname": "*.specpulse.ai", "service": "http://x.svc:80"},
                     {"hostname": "AUTH.specpulse.ai", "service": "http://identity.specpulse-hosted.svc.cluster.local:8080"},
                     {"hostname": "specpulse.ai", "service": "https://edge-proxy.edge.svc.cluster.local:443"},
                     {"hostname": "specpulse.ai", "service": "http://edge-proxy-tunnel.edge.svc.cluster.local:8081"},
                     {"hostname": "specpulse.ai", "service": "http://edge-proxy-tunnel.edge.svc.cluster.local.evil:8080"},
                     {"service": "http://x.svc:80"},
                     # cloudflared's other catch-alls, and names with a trailing dot or in another case
                     {"hostname": "", "service": "http://x.svc:80"},
                     {"hostname": "*", "service": "http://x.svc:80"},
                     {"hostname": " * ", "service": "http://x.svc:80"},
                     {"hostname": "specpulse.ai.", "service": "http://x.svc:80"},
                     {"hostname": "Auth.SpecPulse.AI.", "service": "http://x.svc:80"},
                     {"hostname": "*.specpulse.ai.", "service": "http://x.svc:80"}):
            self.assertNotEqual(render.connector_route_problems(reg, ingress[:-1] + [rule]), [], rule)
        # a fixed status, the proxy's tunnel listener (which answers 404 for an unpublished name: the runtime
        # fixture's tunnel cases), and another zone's names
        for rule in ({"hostname": "specpulse.ai", "service": "http_status:404"}, {"service": "http_status:404"},
                     {"hostname": "specpulse.ai", "service": render.TUNNEL_LISTENER},
                     {"service": render.TUNNEL_LISTENER},
                     {"hostname": "", "service": "http_status:404"}, {"hostname": "*", "service": render.TUNNEL_LISTENER},
                     {"hostname": "specpulse.ai.", "service": render.TUNNEL_LISTENER},
                     {"hostname": "other.specpulse.ai.example", "service": "http://x.svc:80"},
                     {"hostname": "*.example.org", "service": "http://x.svc:80"}):
            self.assertEqual(render.connector_route_problems(reg, ingress[:-1] + [rule]), [], rule)
        # the unpublished wildcard *.c1.sandbox.chifor.me: a cloudflared wildcard over it (any depth), or a rule for any
        # one name it serves, would carry that name past the proxy; a name it does not serve would not
        for rule in ({"hostname": "*.chifor.me", "service": "http://x.svc:80"},
                     {"hostname": "*.sandbox.chifor.me", "service": "http://x.svc:80"},
                     {"hostname": "*.c1.sandbox.chifor.me", "service": "http://x.svc:80"},
                     {"hostname": "app1.c1.sandbox.chifor.me", "service": "http://x.svc:80"},
                     {"hostname": "App1.C1.sandbox.chifor.me.", "service": "http://x.svc:80"}):
            problems = render.connector_route_problems(reg, ingress[:-1] + [rule])
            self.assertTrue(any("*.c1.sandbox.chifor.me" in p for p in problems), (rule, problems))
        for rule in ({"hostname": "c1.sandbox.chifor.me", "service": "http://x.svc:80"},
                     {"hostname": "a.b.c1.sandbox.chifor.me", "service": "http://x.svc:80"},
                     {"hostname": "app1.c1.sandbox.chifor.me", "service": render.TUNNEL_LISTENER}):
            self.assertEqual(render.connector_route_problems(reg, ingress[:-1] + [rule]), [], rule)
        self.assertEqual(render.TUNNEL_LISTENER, "http://edge-proxy-tunnel.edge.svc.cluster.local:8080")
        svc = (ROOT / "kubernetes/apps/apps/edge/proxy/services.yaml").read_text(encoding="utf-8")
        self.assertIn("name: edge-proxy-tunnel", svc)
        self.assertIn("{ name: tunnel, port: 8080, targetPort: tunnel, protocol: TCP }", svc)

    def test_the_app_health_endpoint_is_refused_first(self):
        h = self.reg["hosts"]["specpulse-ai"]
        self.assertEqual(h["routes"][0]["to"], "404")
        self.assertEqual(h["routes_default"], "backend")
        for path in SP_APP_HEALTH:
            self.assertEqual(self.route("specpulse-ai", path), "404", path)
        for path in SP_APP_ROUTES:
            self.assertEqual(self.route("specpulse-ai", path), "default", path)
        body = "\n".join(render._host_body(self.reg, "specpulse-ai", "direct", None))
        self.assertLess(body.index("respond @uri_unsafe 404"), body.index("handle @rt_specpulse_ai_0 {"))
        self.assertLess(body.index("handle @rt_specpulse_ai_0 {\n\t\t\t\t\trespond 404"), body.index("reverse_proxy"))

    def test_the_identity_allowlist(self):
        self.assertEqual(self.reg["hosts"]["specpulse-ai-auth"]["routes_default"], "404")
        for r in self.reg["hosts"]["specpulse-ai-auth"]["routes"]:
            self.assertTrue(r["match"]["path_regexp"].startswith("^/"), r)  # anchored
            self.assertEqual(r["to"], "default", r)
        for path in SP_AUTH_ALLOWED:
            self.assertEqual(self.route("specpulse-ai-auth", path), "default", path)
        for path in SP_AUTH_REFUSED:
            self.assertEqual(self.route("specpulse-ai-auth", path), "404", path)

    def test_uri_guard_refuses_dot_segments_and_encoded_separators(self):
        for target in SP_GUARDED:
            self.assertTrue(re.search(render.URI_GUARD, target), target)
        for target in ["/healthz?x=..", "/auth/callback?state=a%2Fb", "/realms/sp-login/protocol/openid-connect/auth?"
                       "redirect_uri=https%3A%2F%2Fspecpulse.ai%2Fauth%2Fcallback&state=s"]:
            self.assertFalse(re.search(render.URI_GUARD, target), target)  # the query is not the path

    def test_forwarded_headers(self):
        for hid in ("specpulse-ai", "specpulse-ai-auth"):
            body = "\n".join(render._host_body(self.reg, hid, "direct", None))
            self.assertEqual(body.count("reverse_proxy"), body.count("header_up X-Forwarded-Port 443"), hid)
            self.assertNotIn("header_up Host", body)  # Host preserved: plain-HTTP upstreams keep the client's
        upstream = self.reg  # the shared snippet: overwritten, never appended
        text = render.render(upstream)
        snippet = text[text.index("(edge_upstream) {"):]
        snippet = snippet[:snippet.index("\n}\n")]
        for line in ("header_up X-Forwarded-For {client_ip}", "header_up X-Forwarded-Proto https",
                     "header_up X-Forwarded-Host {host}", "header_up X-Real-IP {client_ip}"):
            self.assertIn(line, snippet)


class Certificates(unittest.TestCase):
    """Each registry zone's certificate is issued, mounted where the reloader (and, for the base pair, the Caddyfile)
    reads it, reloaded, probed for each name it serves, and alerted on; and no other zone's pair can hold back the
    base pair (*.chifor.me): not its layer, not its mount, not its site."""

    def setUp(self):
        self.reg = committed()
        docs = yaml.safe_load_all((ROOT / "kubernetes/apps/apps/edge/proxy/daemonset.yaml").read_text(encoding="utf-8"))
        ds = next(d for d in docs if isinstance(d, dict) and d.get("kind") == "DaemonSet")
        self.pod = ds["spec"]["template"]["spec"]
        self.containers = {c["name"]: c for c in self.pod["containers"]}

    def env(self, container):
        return {e["name"]: e["value"] for e in self.containers[container].get("env") or []}

    def certificates(self):
        out = {}
        files = [ROOT / "kubernetes/apps/apps/edge/proxy/certificate.yaml",
                 *sorted((ROOT / "kubernetes/apps/apps/edge/certificates").glob("*.yaml"))]
        for f in files:
            for d in yaml.safe_load_all(f.read_text(encoding="utf-8")):
                if isinstance(d, dict) and d.get("kind") == "Certificate":
                    out[d["metadata"]["name"]] = (f, d)
        return out

    def in_zone(self, zone):
        return [render.fqdn(self.reg, n) for n in sorted(self.reg["hosts"]) if render.zone_of(self.reg, n) == zone]

    def test_every_zone_has_a_certificate_covering_its_hosts(self):
        certs = self.certificates()
        self.assertEqual(set(certs), {z["certificate"] for z in self.reg["zones"].values()},
                         "an edge Certificate no registry zone serves, or a zone without one")
        for zone, z in self.reg["zones"].items():
            f, c = certs[z["certificate"]]
            self.assertEqual(c["metadata"]["namespace"], "edge")
            self.assertEqual(c["spec"]["secretName"], f"{z['certificate']}-tls")
            self.assertEqual(c["spec"]["issuerRef"], {"name": "letsencrypt-cloudflare", "kind": "ClusterIssuer",
                                                      "group": "cert-manager.io"})
            self.assertEqual(c["spec"]["privateKey"]["rotationPolicy"], "Always")
            names = c["spec"]["dnsNames"]
            for host in self.in_zone(zone):
                self.assertTrue(host in names or f"*.{host.split('.', 1)[1]}" in names, f"{host} not covered by {names}")
            # another zone's certificate issues in its own layer, which nothing depends on
            self.assertEqual(f.parent.name, "proxy" if zone == self.reg["zone"] else "certificates", zone)

    def test_the_certificate_layer_is_independent(self):
        layer = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/edge-certificates.yaml").read_text(encoding="utf-8"))
        self.assertEqual(layer["spec"]["path"], "./kubernetes/apps/apps/edge/certificates")
        self.assertIs(layer["spec"]["wait"], True)
        self.assertEqual({d["name"] for d in layer["spec"]["dependsOn"]}, {"apps", "cert-manager-config"})
        proxy = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/edge-proxy.yaml").read_text(encoding="utf-8"))
        self.assertEqual({d["name"] for d in proxy["spec"]["dependsOn"]}, {"apps"})
        # nothing waits for a first issuance in another zone: no Flux Kustomization depends on this layer
        for f in sorted((ROOT / "kubernetes/apps/clusters/ai").glob("*.yaml")):
            for d in yaml.safe_load_all(f.read_text(encoding="utf-8")):
                if isinstance(d, dict) and d.get("kind") == "Kustomization":
                    deps = {x.get("name") for x in (d.get("spec") or {}).get("dependsOn") or []}
                    self.assertNotIn("edge-certificates", deps, f.name)
        d = ROOT / "kubernetes/apps/apps/edge/certificates"
        kz = yaml.safe_load((d / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertEqual(sorted(kz["resources"]), sorted(p.name for p in d.glob("*.yaml") if p.name != "kustomization.yaml"))

    def test_every_zone_pair_is_mounted_and_reloaded(self):
        volumes = {v["name"]: v for v in self.pod["volumes"]}
        by_secret = {v["secret"]["secretName"]: n for n, v in volumes.items() if "secret" in v}
        reloader = self.env("cert-reloader")
        self.assertEqual(set(reloader["CERT_PAIRS"].split()),
                         {f"{z['certificate']}={z['cert_dir']}" for z in self.reg["zones"].values()})
        base = self.reg["zones"][self.reg["zone"]]["certificate"]
        self.assertEqual(reloader["BASE_CERTIFICATE"], base)
        self.assertEqual(reloader["STAGED_DIR"], render.STAGED_DIR)
        caddyfile = render.OUTPUT.read_text(encoding="utf-8")
        sites = render.render_sites(self.reg)
        for zone, z in self.reg["zones"].items():
            vol = by_secret[f"{z['certificate']}-tls"]
            self.assertEqual(volumes[vol]["secret"].get("defaultMode"), 0o440, zone)
            self.assertNotIn("items", volumes[vol]["secret"], zone)  # the whole Secret: a renewal swaps both files
            mounted_in = {c for c, spec in self.containers.items() if vol in {m["name"] for m in spec["volumeMounts"]}}
            for c in mounted_in:
                m = next(m for m in self.containers[c]["volumeMounts"] if m["name"] == vol)
                self.assertEqual(m["mountPath"], z["cert_dir"], (zone, c))
                self.assertIs(m["readOnly"], True, (zone, c))
                self.assertNotIn("subPath", m, (zone, c))
            if zone == self.reg["zone"]:
                # the base pair: required, and read by Caddy from its mount, as it always was
                self.assertNotIn("optional", volumes[vol]["secret"])
                self.assertEqual(mounted_in, {"caddy", "cert-reloader"})
                self.assertIn(f"\ttls {z['cert_dir']}/tls.crt {z['cert_dir']}/tls.key\n", caddyfile)
            else:
                # another zone's pair: optional, read only by the reloader; Caddy reads the staged copy, from the
                # zone's own site file, which the Caddyfile does not contain
                self.assertIs(volumes[vol]["secret"].get("optional"), True, zone)
                self.assertEqual(mounted_in, {"cert-reloader"}, zone)
                self.assertNotIn(z["cert_dir"], caddyfile, zone)
                pem = f"{render.STAGED_DIR}/{z['certificate']}.pem"
                self.assertIn(f"\ttls {pem} {pem}\n", sites[render.site_file(self.reg, zone)], zone)
                for host in self.in_zone(zone):
                    self.assertNotIn(f"https://{host}:8443", caddyfile, host)
        # the staged copies: in memory (private keys), read-only for Caddy, never in the probe
        self.assertEqual(volumes["certs-staged"], {"name": "certs-staged",
                                                   "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}})
        staged = {c: next((m for m in spec["volumeMounts"] if m["name"] == "certs-staged"), None)
                  for c, spec in self.containers.items()}
        self.assertEqual(staged["caddy"], {"name": "certs-staged", "mountPath": render.STAGED_DIR, "readOnly": True})
        self.assertEqual(staged["cert-reloader"], {"name": "certs-staged", "mountPath": render.STAGED_DIR})
        self.assertIsNone(staged["cert-probe"])
        # the probe reads what Caddy serves, never the files
        self.assertEqual({m["name"] for m in self.containers["cert-probe"]["volumeMounts"]}, {"caddyfile", "config"})

    def test_other_zones_are_imported_only_through_the_staged_pointers(self):
        caddyfile = render.OUTPUT.read_text(encoding="utf-8")
        self.assertEqual(caddyfile.count("\nimport "), 1)
        self.assertIn(f"\n{render.SITE_IMPORT}\n", caddyfile)  # top level, a glob: no pointer, no site
        self.assertTrue(render.SITE_IMPORT.endswith("/sites/*.caddy"))
        # the site files are generated, current, in the ConfigMap, and nothing else in the directory is a site
        d = render.OUTPUT.parent
        sites = render.render_sites(self.reg)
        self.assertEqual(set(sites), {render.site_file(self.reg, z) for z in self.reg["zones"] if z != self.reg["zone"]})
        self.assertEqual({p.name for p in d.glob("site-*.caddy")}, set(sites))
        for name, text in sites.items():
            self.assertEqual((d / name).read_text(encoding="utf-8"), text, f"run `just edge-render` and commit {name}")
            self.assertNotIn("\nimport /", text)  # a site imports snippets only, never another file
        kz = yaml.safe_load((d / "kustomization.yaml").read_text(encoding="utf-8"))
        gen = next(g for g in kz["configMapGenerator"] if g["name"] == "edge-proxy-caddy")
        self.assertEqual(set(gen["files"]), {"Caddyfile", "cert-reloader.sh", "cert-probe.sh", *sites})
        # the reloader activates exactly these: a pointer to SITES_SRC/site-<certificate>.caddy, SITES_SRC being
        # where the ConfigMap is mounted
        script = (d / "cert-reloader.sh").read_text(encoding="utf-8")
        self.assertIn('SITES_SRC="${SITES_SRC:-/etc/caddy}"', script)
        self.assertIn('echo "import $SITES_SRC/site-$cert.caddy"', script)
        mounts = {m["name"]: m["mountPath"] for m in self.containers["cert-reloader"]["volumeMounts"]}
        self.assertEqual(mounts["caddyfile"], "/etc/caddy")

    def test_each_site_file_names_its_hosts_as_the_reloader_reads_them(self):
        # cert-reloader.sh site_names() takes the zone's names from the first `https://... {` line, each written
        # `https://<name>:<port>` (8443 direct; 8444 apps, for a zone of App hosts), and refuses to stage a pair that
        # does not cover all of them
        reg = committed()
        for fname, text in render.render_sites(reg, None).items():
            zone = next(z for z, v in reg["zones"].items() if f"site-{v['certificate']}.caddy" == fname)
            port = 8444 if zone == "sandbox.chifor.me" or zone.endswith(".sandbox.chifor.me") else 8443
            line = next(ln for ln in text.splitlines() if re.match(r"^https://.* \{$", ln))
            got = [a.strip() for a in line[:-2].split(",")]
            want = [f"https://{render.fqdn(reg, h)}:{port}" for h in reg["hosts"] if render.zone_of(reg, h) == zone]
            self.assertEqual(sorted(got), sorted(want), fname)
            for a in got:
                self.assertRegex(a, r"^https://[^:/ ]+:844[34]$")
        sh = (ROOT / "kubernetes/apps/apps/edge/proxy/cert-reloader.sh").read_text(encoding="utf-8")
        self.assertIn("sed -n 's#^https://\\([^:/]*\\):844[34]$#\\1#p'", sh)
        self.assertIn('elif ! names_ok "$WORK/$cert.pem" "$(site_names "$cert")"; then', sh)
        self.assertIn("tls_server_name %s", sh)
        self.assertIn("tls_trust_pool file %s/trust.pem", sh)

    def test_the_base_pair_must_cover_every_default_zone_host(self):
        # the Caddyfile's one `# base-names:` line, which cert-reloader.sh base_names() reads, lists exactly the
        # default zone's hosts; the reloader refuses a new base pair that does not cover each
        for reg in (committed(), zoned(committed())):
            text = render.render(reg)
            lines = [ln for ln in text.splitlines() if ln.startswith(render.BASE_NAMES_MARK)]
            self.assertEqual(len(lines), 1)
            want = sorted(render.fqdn(reg, h) for h in reg["hosts"] if render.zone_of(reg, h) == reg["zone"])
            self.assertEqual(sorted(lines[0][len(render.BASE_NAMES_MARK):].split(" ")), want)
            self.assertIn("router.chifor.me", want)
            self.assertNotIn("specpulse.ai", want)
        self.assertEqual(render.BASE_NAMES_MARK, "# base-names: ")
        sh = (ROOT / "kubernetes/apps/apps/edge/proxy/cert-reloader.sh").read_text(encoding="utf-8")
        self.assertIn("sed -n 's/^# base-names: //p' \"$CONFIG\"", sh)
        self.assertIn('elif ! names_ok "$WORK/$cert.pem" "$(base_names)"; then', sh)

    def test_check_refuses_a_site_file_the_registry_does_not_render(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            args = ["--out", str(d / "Caddyfile"), "--dns-out", str(d / "dns.json"),
                    "--lan-hosts-out", str(d / "lan.json")]
            self.assertEqual(render.main(args), 0)
            self.assertEqual(render.main(args + ["--check"]), 0)
            (d / "site-retired.caddy").write_text("https://old.example:8443 {\n}\n", encoding="utf-8")
            self.assertEqual(render.main(args + ["--check"]), 1)
            self.assertEqual(render.main(args), 0)  # a render removes it
            self.assertFalse((d / "site-retired.caddy").exists())
            self.assertEqual(render.main(args + ["--check"]), 0)

    def test_every_certificate_is_probed_by_the_names_it_serves(self):
        entries = self.env("cert-probe")["PROBE_SNIS"].split()
        self.assertNotIn("PROBE_SNI", self.env("cert-probe"))
        # an App host's name is probed on the apps listener (`<name>:8444`), every other on the direct one (no port)
        snis = [e.split(":")[0] for e in entries]
        for e in entries:
            app = e.split(":")[0].endswith(".sandbox.chifor.me")
            self.assertEqual(e.endswith(":8444"), app, e)
            self.assertRegex(e, r"^[a-z0-9.-]+(:8444)?$")
        self.assertIn("edge-smoke.c1.sandbox.chifor.me:8444", entries)
        # a wildcard host is probed by its one concrete name (edge-smoke.<rest>): a wildcard is no SNI
        hosts = {render.probe_name(self.reg, n) for n in self.reg["hosts"]}
        self.assertEqual(set(snis) - hosts, set(), "a probe name that is not a registry host")
        self.assertIn("edge-smoke.c1.sandbox.chifor.me", snis)
        for zone in self.reg["zones"]:
            if zone == self.reg["zone"]:
                self.assertIn("edge-canary.chifor.me", snis)
            else:  # each name its site lists: a selection gone wrong for one of them shows
                probes = {render.probe_name(self.reg, n) for n in self.reg["hosts"] if render.zone_of(self.reg, n) == zone}
                self.assertEqual(probes - set(snis), set(), zone)

    def test_the_expiry_alert_names_every_certificate(self):
        doc = yaml.safe_load((ROOT / "kubernetes/apps/infrastructure/monitoring/edge-proxy-rules.yaml").read_text(encoding="utf-8"))
        rule = next(r for g in doc["spec"]["groups"] for r in g["rules"] if r.get("alert") == "EdgeCertExpiringSoon")
        m = re.search(r'exported_namespace="edge",name=~"([^"]+)"', rule["expr"])
        self.assertEqual(set(m.group(1).split("|")), {z["certificate"] for z in self.reg["zones"].values()})


class SmokeOutput(unittest.TestCase):
    """smoke.py prints no query or fragment of a smoke path or a redirect, and still asserts on the whole value."""

    def run_smoke(self, location, path, contains):
        import contextlib
        import io
        from unittest import mock
        import smoke

        class Resp:
            status = 302

            def read(self, n):
                return b""

            def getheader(self, k):
                return location if k == "Location" else None

        class Conn:
            def __init__(self, *a, **kw):
                pass

            def request(self, *a, **kw):
                self.path = a[1]

            def getresponse(self):
                return Resp()

            def close(self):
                pass

        reg = committed()
        reg["hosts"] = {"router": dict(reg["hosts"]["router"], smoke=[{"status": 302, "path": path,
                                                                       "location_contains": contains}])}
        out = io.StringIO()
        with mock.patch.object(smoke, "PinnedHTTPS", Conn), mock.patch.object(smoke.render, "load", lambda: reg), \
                contextlib.redirect_stdout(out):
            smoke.main(["--insecure"])
        return out.getvalue()

    def test_no_query_or_fragment_is_printed(self):
        loc = "https://auth.example/realms/x/protocol/openid-connect/auth?state=SMOKE-STATE-1a2b&code=SMOKE-CODE-3c4d#frag=SMOKE-FRAG-5e6f"
        out = self.run_smoke(loc, "/auth/ready?token=SMOKE-PATH-7a8b#x=SMOKE-PFRAG-9c0d", "code=SMOKE-CODE-3c4d")
        for sentinel in ("SMOKE-STATE", "SMOKE-CODE", "SMOKE-FRAG", "SMOKE-PATH", "SMOKE-PFRAG"):
            self.assertNotIn(sentinel, out)
        self.assertIn("ok   router.chifor.me/auth/ready?…", out)  # the assertion saw the whole Location
        self.assertIn("-> https://auth.example/realms/x/protocol/openid-connect/auth?…", out)
        # a failing assertion prints the cut Location too (the expected fragment is the committed registry's)
        out = self.run_smoke(loc, "/p?token=SMOKE-PATH-7a8b", "code=SMOKE-OTHER-1111")
        self.assertIn("FAIL router.chifor.me/p?…", out)
        self.assertIn("[Location 'https://auth.example/realms/x/protocol/openid-connect/auth?…' lacks", out)
        for sentinel in ("SMOKE-STATE", "SMOKE-CODE", "SMOKE-FRAG", "SMOKE-PATH"):
            self.assertNotIn(sentinel, out)

    def test_shown(self):
        import smoke
        self.assertEqual(smoke.shown("/a/b"), "/a/b")
        self.assertEqual(smoke.shown("/a?b=1#c"), "/a?…")
        self.assertEqual(smoke.shown("/a#c?d"), "/a?…")
        self.assertEqual(smoke.shown("https://x/y"), "https://x/y")


class EffectiveMode(unittest.TestCase):
    def test_default_follows_edge_default(self):
        reg = committed()
        self.assertEqual(render.effective_mode(reg, "router"), reg["edge_default"])
        reg["edge_default"] = "direct"
        self.assertEqual(render.effective_mode(reg, "router"), "direct")

    def test_pins_and_force_tunnel(self):
        reg = committed()
        reg["edge_default"] = "direct"
        self.assertEqual(render.effective_mode(reg, "dsh"), "tunnel")  # pinned
        reg["hosts"]["router"]["edge"] = "direct"
        reg["force_tunnel"] = True
        self.assertEqual(render.effective_mode(reg, "router"), "tunnel")  # force beats every pin


class DnsRecords(unittest.TestCase):
    """kubernetes/edge/dns-records.json: the records dns.tf creates, from render.py's effective_mode()."""

    def test_one_shape_per_mode(self):
        reg = committed()
        reg["edge_default"] = "direct"
        reg["hosts"]["edge-canary"]["edge"] = "tunnel"
        recs = render.dns_records(reg)
        tunnel = f"{reg['tunnel_id']}.cfargotunnel.com"
        self.assertEqual(recs["router"], {"mode": "direct", "type": "CNAME", "content": "chifor.me", "proxied": False, "ttl": 60})
        self.assertEqual(recs["edge-canary"], {"mode": "tunnel", "type": "CNAME", "content": tunnel, "proxied": True, "ttl": 1})
        reg["hosts"]["edge-canary"].update(exposure="private")
        reg["hosts"]["edge-canary"].pop("edge")
        self.assertEqual(render.dns_records(reg)["edge-canary"],
                         {"mode": "private", "type": "A", "content": reg["vip"], "proxied": False, "ttl": 60})

    def test_every_host_once_and_modes_agree_with_the_proxy(self):
        reg = committed()
        for default in ("tunnel", "direct"):
            for force in (False, True):
                reg["edge_default"], reg["force_tunnel"] = default, force
                recs = render.dns_records(reg)
                self.assertEqual(set(recs), {n for n in reg["hosts"] if render.published(reg, n)})
                for name, rec in recs.items():
                    self.assertEqual(rec["mode"], render.effective_mode(reg, name), name)

    def test_an_unpublished_host_has_no_record_in_any_variant(self):
        reg = zoned(committed(), publish=False)
        reg["hosts"]["ex-private"] = copy.deepcopy(reg["hosts"]["specpulse"]) | {"publish": False}
        for default in ("tunnel", "direct"):
            for force in (False, True):
                reg["edge_default"], reg["force_tunnel"] = default, force
                recs = render.dns_records(reg)
                self.assertNotIn("ex-apex", recs)
                self.assertNotIn("ex-private", recs)
                self.assertIn("router", recs)

    def test_zoned_records_carry_their_zone_and_name(self):
        reg = zoned(committed())
        recs = render.dns_records(reg)
        self.assertEqual(recs["ex-apex"]["zone"], "example.net")
        self.assertEqual(recs["ex-apex"]["fqdn"], "example.net")
        # a host that declares neither keeps the record it had (dns.tf defaults name and zone)
        self.assertNotIn("zone", recs["router"])
        self.assertNotIn("fqdn", recs["router"])

    def test_direct_records_target_direct_target_not_their_zone(self):
        reg = zoned(committed())
        reg["hosts"]["ex-apex"]["edge"] = "direct"
        rec = render.dns_records(reg)["ex-apex"]
        self.assertEqual((rec["type"], rec["content"], rec["proxied"]), ("CNAME", "chifor.me", False))
        self.assertNotEqual(rec["content"], rec["fqdn"])  # never a CNAME to itself

    def test_force_tunnel_never_publishes_a_private_host(self):
        reg = committed()
        reg["force_tunnel"] = True
        reg["hosts"]["edge-canary"].update(exposure="private")
        reg["hosts"]["edge-canary"].pop("edge")
        self.assertEqual(render.dns_records(reg)["edge-canary"]["type"], "A")

    def test_digest_ignores_carriage_returns_only(self):
        text = render.REGISTRY.read_bytes().decode("utf-8")
        self.assertEqual(render.registry_digest(text), render.registry_digest(text.replace("\n", "\r\n")))
        self.assertNotEqual(render.registry_digest(text), render.registry_digest(text + "#\n"))

    def test_main_hashes_the_text_it_validated(self):
        # an editor saving the registry between validation and hashing must not pair the records
        # rendered from the old text with the new text's hash (codex impl-review P4 round 2)
        import json
        import tempfile
        from unittest import mock
        text = render.REGISTRY.read_bytes().decode("utf-8")
        real_validate = render.validate
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            reg = d / "hostnames.yaml"
            reg.write_text(text, encoding="utf-8", newline="")

            def validate_then_save(r):
                errors = real_validate(r)
                reg.write_text(text + "# saved by an editor mid-render\n", encoding="utf-8", newline="")
                return errors
            with mock.patch.object(render, "validate", validate_then_save):
                rc = render.main(["--registry", str(reg), "--out", str(d / "Caddyfile"), "--dns-out", str(d / "dns.json"),
                                  "--lan-hosts-out", str(d / "lan-hosts.json")])
            self.assertEqual(rc, 0)
            doc = json.loads((d / "dns.json").read_text(encoding="utf-8"))
            self.assertEqual(doc["registry_sha256"], render.registry_digest(text))

    def test_a_test_profile_never_writes_dns(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            for bad in ("{}", "null", "[]"):
                (d / "p.json").write_text(bad, encoding="utf-8")
                rc = render.main(["--test-profile", str(d / "p.json"), "--out", str(d / "Caddyfile"),
                                  "--dns-out", str(d / "dns.json")])
                self.assertEqual(rc, 1, bad)
            (d / "p.json").write_text('{"allow": []}', encoding="utf-8")
            with mock.patch.object(render, "render", lambda reg, profile: "# fixture\n"), \
                    mock.patch.object(render, "render_sites", lambda reg, profile: {}):
                rc = render.main(["--test-profile", str(d / "p.json"), "--out", str(d / "Caddyfile"),
                                  "--dns-out", str(d / "dns.json")])
            self.assertEqual(rc, 0)
            self.assertTrue((d / "Caddyfile").exists())
            self.assertFalse((d / "dns.json").exists())

    def test_committed_file_is_current(self):
        text = render.render_dns(committed(), render.REGISTRY.read_bytes().decode("utf-8"))
        self.assertEqual(render.DNS_OUTPUT.read_text(encoding="utf-8"), text,
                         "run `just edge-render` and commit kubernetes/edge/dns-records.json")

    def test_binding_covers_every_record_and_the_registry(self):
        import json
        text = render.REGISTRY.read_bytes().decode("utf-8")
        doc = json.loads(render.render_dns(committed(), text))
        recs = doc["records"]
        self.assertEqual(doc["binding_sha256"], render.records_binding(text, recs))
        # a valid-shape substitution, a dropped record, an emptied map, another registry: all differ
        sub = json.loads(json.dumps(recs))
        sub["router"] = {"mode": "direct", "type": "CNAME", "content": "chifor.me", "proxied": False, "ttl": 60}
        dropped = {k: v for k, v in recs.items() if k != "router"}
        for other in (render.records_binding(text, sub), render.records_binding(text, dropped),
                      render.records_binding(text, {}), render.records_binding(text + "#\n", recs)):
            self.assertNotEqual(doc["binding_sha256"], other)

    def test_dns_tf_consumes_the_file_behind_blocking_guards(self):
        tf = (ROOT / "kubernetes/infra/cloudflare/dns.tf").read_text(encoding="utf-8")
        self.assertIn("dns-records.json", tf)
        self.assertIn('replace(file("${path.module}/../../edge/hostnames.yaml"), "\\r", "")', tf)
        # the artifact guards sit on an output, which every plan evaluates however many records exist
        guard = tf[tf.index('output "edge_dns_artifact"'):tf.index('resource "cloudflare_dns_record" "edge"')]
        self.assertIn("local.edge_dns.registry_sha256 == sha256(local.edge_registry)", guard)
        self.assertIn('local.edge_dns.binding_sha256 == sha256("${local.edge_registry}\\n${jsonencode(local.edge_dns.records)}")', guard)
        self.assertIn("setsubtract(keys(local.edge_dns.records), local.edge_registry_hosts)", guard)
        self.assertIn("setsubtract(local.edge_registry_hosts, keys(local.edge_dns.records))", guard)
        self.assertEqual(guard.count("precondition {"), 5)
        # the same on every record too: a `-target` plan prunes an output with no resource ancestors. Guard 6 is
        # per record there (each.key, not a loop), test_dns_tf_publishes_only_published_hosts_in_their_zones
        resource = tf[tf.index('resource "cloudflare_dns_record" "edge"'):]
        for line in [ln.strip() for ln in guard.splitlines() if ln.strip().startswith(("condition", "&& length"))]:
            if line != "condition = alltrue([for k, r in local.edge_dns.records :":
                self.assertIn(line, resource)
        self.assertEqual(resource.count("precondition {"), 10)  # the 10th: specpulse.ai records wait for the zone
        # a direct record needs a DNS-only direct target (read, never managed here)
        self.assertIn('data "cloudflare_dns_records" "apex"', tf)
        self.assertIn("name    = { exact = local.direct_target }", tf)
        self.assertIn('each.value.mode != "direct" || local.apex_direct_ok', resource)
        # no second implementation of the mode rule, and no warn-only check block
        for word in ("edge_default", "force_tunnel", "check \""):
            self.assertNotIn(word, tf)

    def test_dns_tf_publishes_only_published_hosts_in_their_zones(self):
        tf = (ROOT / "kubernetes/infra/cloudflare/dns.tf").read_text(encoding="utf-8")
        resource = tf[tf.index('resource "cloudflare_dns_record" "edge"'):]
        # the expected set is the published hosts (publish defaults to true, as in render.published)
        self.assertIn("edge_registry_hosts = [for k, h in yamldecode(local.edge_registry).hosts : k if try(h.publish, true)]",
                      tf)
        # and each record checks it itself, so a `-target` plan of an unpublished record fails too
        self.assertIn("condition     = contains(local.edge_registry_hosts, each.key)", resource)
        # zones: the module's map, the record's own zone and name, defaulting to what they were before zones
        self.assertIn('"chifor.me"    = var.zone_id', tf)
        self.assertIn('"specpulse.ai" = "d1529cf706dc047f91da5c71abe722f6"', tf)
        self.assertIn("zone_id = local.edge_zone_ids[try(each.value.zone, local.edge_dns.zone)]", resource)
        self.assertIn('name    = try(each.value.fqdn, "${each.key}.${local.edge_dns.zone}")', resource)
        self.assertIn("contains(keys(local.edge_zone_ids), try(r.zone, local.edge_dns.zone))", resource)
        # the direct target is not the zone, and never the record's own name (no CNAME to itself)
        self.assertIn('direct_target = "chifor.me"', tf)
        self.assertIn("each.value.content == local.direct_target", resource)
        self.assertIn('try(each.value.fqdn, "${each.key}.${local.edge_dns.zone}") != local.direct_target', resource)
        self.assertNotIn("each.value.content == local.edge_dns.zone", resource)
        # guard 6: each record's zone and name are the registry's, derived in the module (as zone_of and fqdn),
        # on the output and on the record; scripts/tests/cloudflare_dns_guards.py runs it against forged artifacts
        self.assertIn('zone = try(h.zone, local.edge_registry_doc.zone)', tf)
        self.assertIn('fqdn = (try(h.name, k) == "@" ? try(h.zone, local.edge_registry_doc.zone)', tf)
        self.assertIn('} if try(h.publish, true)', tf)
        output = tf[tf.index('output "edge_dns_artifact"'):tf.index('resource "cloudflare_dns_record" "edge"')]
        self.assertIn("try(local.edge_expected_names[k].fqdn, null) == try(r.fqdn, \"${k}.${local.edge_dns.zone}\")",
                      output)
        self.assertIn("try(local.edge_expected_names[each.key].fqdn, null) == try(each.value.fqdn, "
                      "\"${each.key}.${local.edge_dns.zone}\")", resource)
        self.assertIn("try(local.edge_expected_names[each.key].zone, null) == try(each.value.zone, local.edge_dns.zone)",
                      resource)
        reg = committed()
        self.assertEqual(reg["direct_target"], "chifor.me")
        # every zone that holds a published host has a zone id; a zone of unpublished hosts (sandbox.chifor.me, not a
        # Cloudflare zone: its names live in chifor.me's) has no record, so it needs none, and guard 4 refuses a
        # record in it until one is mapped
        ids = tf[tf.index("edge_zone_ids = {"):]
        ids = set(re.findall(r'^\s*"([a-z0-9.-]+)"\s*=', ids[:ids.index("}")], re.M))
        self.assertEqual(ids, {"chifor.me", "specpulse.ai"})
        self.assertEqual({render.zone_of(reg, n) for n in reg["hosts"] if render.published(reg, n)} - ids, set(),
                         "a zone with a published host and no zone id in dns.tf local.edge_zone_ids")
        self.assertNotIn("sandbox.chifor.me", ids)
        self.assertFalse([n for n in reg["hosts"] if render.zone_of(reg, n) == "sandbox.chifor.me"
                          and render.published(reg, n)])


class SpecpulseZoneSettings(unittest.TestCase):
    """kubernetes/infra/cloudflare/specpulse-zone.tf (plan phase 4): what Cloudflare does to specpulse.ai's traffic
    before cloudflared. Bot Fight Mode off; no cache, no challenge, no rewriting on the authentication paths; one
    free-plan rate limit on /auth/start. Text checks, as for dns.tf (the operator runs every plan)."""
    TF = ROOT / "kubernetes/infra/cloudflare/specpulse-zone.tf"
    # the app's sign-in and sign-out routes (cchifor/specpulse src/specpulse/hosted/gateway.py at 2e90a8b)
    AUTH_ROUTES = ["/login", "/signup", "/auth/start", "/auth/go", "/auth/ready", "/auth/callback", "/logout",
                   "/api/v1/commands/logout"]

    def setUp(self):
        self.tf = self.TF.read_text(encoding="utf-8")

    def block(self, kind, name):
        start = self.tf.index(f'resource "{kind}" "{name}" {{')
        return self.tf[start:self.tf.index("\n}\n", start) + 1]

    @staticmethod
    def auth_path(host, path):
        """The Python reading of local.specpulse_auth_paths (pinned to the text below)."""
        return host == "auth.specpulse.ai" or (host == "specpulse.ai" and (
            path.startswith("/auth/") or path in {"/login", "/signup", "/logout", "/api/v1/commands/logout"}))

    def test_every_resource_is_in_the_specpulse_zone(self):
        self.assertIn('specpulse_zone_id = local.edge_zone_ids["specpulse.ai"]', self.tf)
        resources = re.findall(r'^resource "([a-z_]+)" "([a-z_]+)" \{', self.tf, re.M)
        self.assertEqual(sorted(resources), [("cloudflare_bot_management", "specpulse"),
                                             ("cloudflare_ruleset", "specpulse_cache"),
                                             ("cloudflare_ruleset", "specpulse_config"),
                                             ("cloudflare_ruleset", "specpulse_ratelimit")])
        for kind, name in resources:
            body = self.block(kind, name)
            self.assertRegex(body, r"\n  zone_id\s+= local\.specpulse_zone_id\n", name)
            self.assertNotIn("var.zone_id", body, name)

    def test_each_ruleset_takes_its_phase_and_name_from_the_live_check(self):
        # the records' live check looks for exactly the entrypoints these rulesets are
        # and the rule inside each: the same action and expression
        self.assertIn('    cache = {\n      phase  = "http_request_cache_settings", name = "specpulse.ai cache settings"\n'
                      '      action = "set_cache_settings", expression = local.specpulse_auth_paths\n    }', self.tf)
        self.assertIn('    config = {\n      phase  = "http_config_settings", name = "specpulse.ai configuration settings"\n'
                      '      action = "set_config", expression = local.specpulse_auth_paths\n    }', self.tf)
        self.assertIn('    ratelimit = {\n      phase  = "http_ratelimit", name = "specpulse.ai rate limiting"\n'
                      '      action = "block", expression = "(http.request.uri.path eq \\"/auth/start\\")"\n    }', self.tf)
        for key, name in (("cache", "specpulse_cache"), ("config", "specpulse_config"), ("ratelimit", "specpulse_ratelimit")):
            body = self.block("cloudflare_ruleset", name)
            self.assertIn(f"name        = local.specpulse_rulesets.{key}.name\n", body)
            self.assertIn(f"phase       = local.specpulse_rulesets.{key}.phase\n", body)
            self.assertRegex(body, rf"\n    expression\s+= local\.specpulse_rulesets\.{key}\.expression\n")
            self.assertRegex(body, rf"\n    action\s+= local\.specpulse_rulesets\.{key}\.action\n")

    def test_the_zone_records_wait_for_the_live_settings(self):
        # dns.tf refuses a specpulse.ai record unless the zone's settings are live, read at plan time; the reads
        # happen only once the zone has a record (scripts/tests/cloudflare_dns_guards.py plans it both ways)
        dns = (ROOT / "kubernetes/infra/cloudflare/dns.tf").read_text(encoding="utf-8")
        self.assertIn('condition     = try(each.value.zone, local.edge_dns.zone) != "specpulse.ai" || '
                      "local.specpulse_zone_live", dns)
        for ds in ("cloudflare_bot_management", "cloudflare_rulesets"):
            start = self.tf.index(f'data "{ds}" "specpulse_live" {{')
            body = self.tf[start:self.tf.index("\n}\n", start)]
            self.assertIn("count   = length(local.specpulse_records) > 0 ? 1 : 0", body)
            self.assertIn("zone_id = local.specpulse_zone_id", body)
        # each entrypoint's rules, read by the id the list gives (none before the zone has a record)
        self.assertIn('data "cloudflare_ruleset" "specpulse_live" {\n'
                      "  for_each = { for k, ids in local.specpulse_live_ids : k => ids[0] if length(ids) == 1 }\n"
                      "  zone_id  = local.specpulse_zone_id\n  id       = each.value\n}", self.tf)
        # every check by name (the refusal lists the failing ones): the zone's switches and entrypoints, and in each
        # entrypoint its one rule, enabled, with the reviewed action, expression and parameters. Compared with the
        # whitespace collapsed, so `tofu fmt`'s alignment does not matter
        flat = " ".join(self.tf.split())
        for check in ("bot_fight_mode_off = try(data.cloudflare_bot_management.specpulse_live[0].fight_mode, null) == false",
                      "js_detections_off = try(data.cloudflare_bot_management.specpulse_live[0].enable_js, null) == false",
                      'entrypoints_exact = local.specpulse_live_entrypoints == toset([for rs in values(local.specpulse_rulesets) : '
                      '"${rs.phase} ${rs.name}"])',
                      'if r.kind == "zone"',
                      '"${k}_one_rule" = length(try(local.specpulse_live_rules[k], [])) == 1',
                      '"${k}_enabled" = try(local.specpulse_live_rule[k].enabled, null) == true',
                      '"${k}_action" = try(local.specpulse_live_rule[k].action, null) == rs.action',
                      # whitespace collapsed on both sides: Cloudflare may return the expression reformatted
                      '"${k}_expression" = (try(trimspace(replace(local.specpulse_live_rule[k].expression, "/\\\\s+/", " ")), null) '
                      '== trimspace(replace(rs.expression, "/\\\\s+/", " ")))',
                      '{ for p, v in local.specpulse_cache_parameters : "cache_param_${p}" => '
                      "try(local.specpulse_live_rule.cache.action_parameters[p], null) == v }",
                      '{ for p, v in local.specpulse_config_parameters : "config_param_${p}" => '
                      "try(local.specpulse_live_rule.config.action_parameters[p], null) == v }",
                      "ratelimit_period = try(local.specpulse_live_rule.ratelimit.ratelimit.period, null) == "
                      "local.specpulse_auth_start_limit.period",
                      "ratelimit_requests_per_period = try(local.specpulse_live_rule.ratelimit.ratelimit.requests_per_period, "
                      "null) == local.specpulse_auth_start_limit.requests",
                      "ratelimit_mitigation_timeout = try(local.specpulse_live_rule.ratelimit.ratelimit.mitigation_timeout, "
                      "null) == local.specpulse_auth_start_limit.mitigation",
                      "ratelimit_characteristics = (try(sort(local.specpulse_live_rule.ratelimit.ratelimit.characteristics), "
                      "null) == sort(local.specpulse_auth_start_characteristics))",
                      # and nothing else set that changes what a rule does: no other parameter, credential check or
                      # rate-limit field (unset is null or empty; an object counts only if a field of it is set)
                      '"${k}_params_reviewed_only" = (join(",", try(sort([for p, v in '
                      "local.specpulse_live_rule[k].action_parameters : p if v != null && try(length(v) > 0, true) && "
                      "try(anytrue([for x in values(v) : x != null]), true) ]), [])) == "
                      "local.specpulse_reviewed_parameters[k])",
                      '"${k}_no_credential_check" = length(try([for f, v in '
                      'local.specpulse_live_rule[k].exposed_credential_check : f if v != null && v != ""], [])) == 0',
                      '{ for k in ["cache", "config"] : "${k}_no_ratelimit" => length(try([for f, v in '
                      "local.specpulse_live_rule[k].ratelimit : f if v != null && v != false && v != 0 && "
                      "try(length(v) > 0, true)], [])) == 0 }",
                      'ratelimit_fields_reviewed_only = (join(",", try(sort([for p, v in '
                      'local.specpulse_live_rule.ratelimit.ratelimit : p if p != "counting_expression" && v != null && '
                      "v != false && v != 0 && try(length(v) > 0, true)]), [])) == local.specpulse_ratelimit_fields)",
                      'ratelimit_counting_expression = contains(["", '
                      'trimspace(replace(local.specpulse_rulesets.ratelimit.expression, "/\\\\s+/", " "))], '
                      'trimspace(replace(try(coalesce(local.specpulse_live_rule.ratelimit.ratelimit.counting_expression), '
                      '""), "/\\\\s+/", " ")))',
                      'cache = join(",", sort(keys(local.specpulse_cache_parameters)))',
                      'config = join(",", sort(keys(local.specpulse_config_parameters)))',
                      'ratelimit = ""',
                      'specpulse_ratelimit_fields = join(",", ["characteristics", "mitigation_timeout", "period", '
                      '"requests_per_period"])',
                      "specpulse_live_failing = sort([for name, ok in local.specpulse_live_checks : name if !ok])",
                      "specpulse_zone_live = length(local.specpulse_records) > 0 && "
                      "length(local.specpulse_live_failing) == 0"):
            self.assertIn(check, flat)
        # the refusal names the failing checks
        self.assertIn('whose settings are not live, failing: ${join(", ", local.specpulse_live_failing)}', dns)
        # and the parameters checked are the ones the rulesets set
        self.assertIn("specpulse_cache_parameters = { cache = false }", self.tf)
        # no resource reference: a plan targeted at a chifor.me record never takes this zone's resources along. It
        # does take the data sources (each record's guard refers to the check), so once the zone has a record that
        # plan reads the zone, and a read that fails fails it (cloudflare_dns_guards.py,
        # published-read-fails-other-record)
        live = self.tf[self.tf.index("  specpulse_live_entrypoints = "):self.tf.index('data "cloudflare_bot_management"')]
        self.assertIn('output "specpulse_zone_live" {', live)  # the diagnostics, null until the zone has a record
        self.assertNotRegex(live, r"(?<!data\.)\bcloudflare_(ruleset|bot_management)\.specpulse")

    def test_bot_fight_mode_and_js_detections_off(self):
        body = self.block("cloudflare_bot_management", "specpulse")
        self.assertRegex(body, r"\n  fight_mode = false\n")
        self.assertRegex(body, r"\n  enable_js = false\n")

    def test_the_authentication_paths(self):
        self.assertIn('"(http.host eq \\"auth.specpulse.ai\\")",', self.tf)
        self.assertIn('"(http.host eq \\"specpulse.ai\\" and (starts_with(http.request.uri.path, \\"/auth/\\") or '
                      'http.request.uri.path in {\\"/login\\" \\"/signup\\" \\"/logout\\" \\"/api/v1/commands/logout\\"}))",',
                      self.tf)
        for path in self.AUTH_ROUTES:
            self.assertTrue(self.auth_path("specpulse.ai", path), path)
        for path in SP_AUTH_ALLOWED + SP_AUTH_REFUSED:
            self.assertTrue(self.auth_path("auth.specpulse.ai", path), path)
        for path in set(SP_APP_ROUTES) - set(self.AUTH_ROUTES):
            self.assertFalse(self.auth_path("specpulse.ai", path), path)  # the app's other pages keep the defaults
        self.assertFalse(self.auth_path("router.chifor.me", "/auth/start"))

    def test_no_cache_and_no_challenge_on_the_authentication_paths(self):
        cache = self.block("cloudflare_ruleset", "specpulse_cache")
        self.assertIn("phase       = local.specpulse_rulesets.cache.phase", cache)
        self.assertIn("expression        = local.specpulse_rulesets.cache.expression", cache)
        self.assertIn("action            = local.specpulse_rulesets.cache.action", cache)
        self.assertIn("action_parameters = local.specpulse_cache_parameters", cache)
        self.assertIn("specpulse_cache_parameters = { cache = false }", self.tf)
        config = self.block("cloudflare_ruleset", "specpulse_config")
        self.assertIn("phase       = local.specpulse_rulesets.config.phase", config)
        self.assertIn("expression        = local.specpulse_rulesets.config.expression", config)
        self.assertIn("action            = local.specpulse_rulesets.config.action", config)
        self.assertIn("action_parameters = local.specpulse_config_parameters", config)
        params = self.tf[self.tf.index("  specpulse_config_parameters = {"):]
        params = params[:params.index("\n  }\n")]
        for setting in ("bic                      = false", 'security_level           = "essentially_off"',
                        "email_obfuscation        = false", "automatic_https_rewrites = false",
                        "rocket_loader            = false"):
            self.assertIn(setting, params)
        self.assertEqual(len(params.splitlines()), 6)  # those five, nothing else
        for body in (cache, config):
            self.assertEqual(len(re.findall(r"\n    expression\s+=", body)), 1)  # one rule each
            self.assertIn("enabled = true", body.replace("enabled           = true", "enabled = true"))

    def test_the_rate_limit_is_free_plan_shaped_and_stated(self):
        rl = self.block("cloudflare_ruleset", "specpulse_ratelimit")
        self.assertIn("phase       = local.specpulse_rulesets.ratelimit.phase", rl)
        # path only: the free plan has no method or host predicate; /auth/start exists on the app host alone
        self.assertIn('action = "block", expression = "(http.request.uri.path eq \\"/auth/start\\")"', self.tf)
        self.assertIn("expression  = local.specpulse_rulesets.ratelimit.expression", rl)
        self.assertIn("action      = local.specpulse_rulesets.ratelimit.action", rl)
        self.assertIn("characteristics     = local.specpulse_auth_start_characteristics", rl)
        self.assertIn('specpulse_auth_start_characteristics = ["cf.colo.id", "ip.src"]', self.tf)
        self.assertRegex(self.tf, r"specpulse_auth_start_limit\s+= \{ requests = 5, period = 10, mitigation = 10 \}")
        for attr, key in (("period", "period"), ("requests_per_period", "requests"), ("mitigation_timeout", "mitigation")):
            self.assertRegex(rl, rf"\n      {attr}\s+= local\.specpulse_auth_start_limit\.{key}\n")
        self.assertEqual(len(re.findall(r"\n    expression\s+=", rl)), 1)
        # enabled, and nothing else says otherwise (cloudflare_dns_guards.py asserts it on the evaluated plan too)
        self.assertRegex(rl, r"\n    enabled = true\n")
        self.assertEqual(rl.count("enabled"), 1)
        self.assertTrue(self.auth_path("specpulse.ai", "/auth/start"))  # and it is never cached or challenged


class LanHosts(unittest.TestCase):
    """kubernetes/edge/lan-hosts.json: the names LAN clients off the gateway resolver pin to the VIP
    (ansible/roles/lan_direct_dns): exactly the lan_dns hosts the gateway serves, nothing else."""

    def test_committed_file_is_current(self):
        self.assertEqual(render.LAN_HOSTS_OUTPUT.read_text(encoding="utf-8"), render.render_lan_hosts(committed()),
                         "run `just edge-render` and commit kubernetes/edge/lan-hosts.json")

    def test_exactly_the_lan_dns_hosts_as_fqdns_and_the_vip(self):
        import json
        reg = committed()
        doc = json.loads(render.render_lan_hosts(reg))
        self.assertEqual(doc["vip"], reg["vip"])
        # not a wildcard: the runner role writes these into /etc/hosts (the gateway serves the wildcard itself)
        want = sorted(render.fqdn(reg, n) for n, h in reg["hosts"].items() if h["lan_dns"] and not render.is_wildcard(reg, n))
        self.assertEqual(doc["hosts"], want)
        self.assertIn(f"router.{reg['zone']}", doc["hosts"])
        self.assertTrue(reg["hosts"]["sandbox-c1-apps"]["lan_dns"])
        self.assertFalse([h for h in doc["hosts"] if "*" in h])
        self.assertTrue(all(not h["lan_dns"] or render.is_wildcard(reg, n)
                            for n, h in reg["hosts"].items() if render.fqdn(reg, n) not in doc["hosts"]))

    def test_cluster_hosts_are_exactly_the_cluster_dns_hosts_and_a_subset(self):
        import json
        reg = committed()
        doc = json.loads(render.render_lan_hosts(reg))
        want = sorted(render.fqdn(reg, n) for n, h in reg["hosts"].items() if h.get("cluster_dns"))
        self.assertEqual(doc["cluster_hosts"], want)
        # what the two Talos modules read (extraHostEntries): unchanged since the 2026-12-08 amendment
        self.assertEqual(want, ["relay.chifor.me", "router.chifor.me"])
        self.assertTrue(set(doc["cluster_hosts"]) <= set(doc["cluster_access_hosts"]) <= set(doc["hosts"]))
        self.assertEqual(doc["cluster_access_hosts"],
                         sorted(render.fqdn(reg, n) for n, h in reg["hosts"].items() if h.get("cluster_access")))

    def test_admission_without_pinning_leaves_the_node_entries_alone(self):
        import json
        reg = zoned(committed(), cluster_access=True)
        before = json.loads(render.render_lan_hosts(committed()))
        doc = json.loads(render.render_lan_hosts(reg))
        self.assertEqual(doc["cluster_hosts"], before["cluster_hosts"])
        self.assertIn("example.net", doc["cluster_access_hosts"])
        self.assertIn("example.net", doc["hosts"])
        self.assertEqual(doc["hosts"], sorted(doc["hosts"]))

    def test_talos_modules_read_only_vip_and_cluster_hosts(self):
        # cluster_access_hosts and the zoned names must not reach the node host entries
        for tf in ("kubernetes/infra/talos.tf", "kubernetes/infra/agent-nodes/talos.tf"):
            text = (ROOT / tf).read_text(encoding="utf-8")
            self.assertIn("lan-hosts.json", text, tf)
            self.assertIn(".cluster_hosts", text, tf)
            self.assertNotIn("cluster_access_hosts", text, tf)

    def test_check_fails_when_the_file_is_stale(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            args = ["--out", str(d / "Caddyfile"), "--dns-out", str(d / "dns.json"), "--lan-hosts-out", str(d / "lan.json")]
            self.assertEqual(render.main(args), 0)
            self.assertEqual(render.main(args + ["--check"]), 0)
            (d / "lan.json").write_text("{}\n", encoding="utf-8")
            self.assertEqual(render.main(args + ["--check"]), 1)


class Parity(unittest.TestCase):
    """Every registry backend equals the routing it replaces, except the INTENDED differences."""

    def setUp(self):
        with open(FROZEN, encoding="utf-8") as f:
            self.rules = yaml.safe_load(f)["ingress"]
        self.reg = committed()

    def by_host(self):
        out = {}
        for r in self.rules:
            if "hostname" in r:
                out.setdefault(r["hostname"], []).append(r)
        return out

    def test_same_hostnames(self):
        frozen = set(self.by_host())
        ids = {render.fqdn(self.reg, n): n for n in self.reg["hosts"]}
        ours = set(ids)
        self.assertEqual(sorted(frozen - ours - set(DROPPED)), [], "cloudflared hosts missing from the registry")
        new = {ids[h] for h in ours - frozen}
        self.assertEqual(sorted(new - {k for k, v in INTENDED.items() if v == "new"}), [],
                         "registry hosts with no cloudflared counterpart")

    def test_backends_match(self):
        for host, rules in self.by_host().items():
            if host in DROPPED:
                continue
            name = {render.fqdn(self.reg, n): n for n in self.reg["hosts"]}[host]
            h = self.reg["hosts"][name]
            default = [r for r in rules if "path" not in r]
            self.assertEqual(len(default), 1, host)
            want = default[0]["service"]
            if want.startswith("http_status:404"):
                self.assertEqual(h.get("routes_default"), "404", f"{host}: cloudflared answered 404 by default")
            else:
                self.assertEqual(h["backend"]["url"], want, f"{host}: backend")
            origin = default[0].get("originRequest") or {}
            self.assertEqual(bool(origin.get("noTLSVerify")), bool(h["backend"].get("tls_insecure_skip_verify")),
                             f"{host}: TLS verification")
            if "caPool" in origin:
                self.assertEqual(h["backend"].get("tls_server_name"), origin["originServerName"], host)
                self.assertTrue(h["backend"].get("tls_ca"), f"{host}: CA pinning kept")
            if "httpHostHeader" in origin:
                self.assertEqual(INTENDED.get(name), "host-sni", f"{host}: Host header change not listed")
            frozen_routes = []
            for r in rules:
                if "path" not in r:
                    continue
                if r["service"].startswith("http_status"):
                    # cloudflared refused these paths outright; the raw-URI guard does that here
                    self.assertTrue(h.get("uri_guard"), f"{host}: deny rule {r['path']} needs uri_guard")
                    continue
                frozen_routes.append((r["path"], r["service"]))
            ours = [(rt["match"]["path_regexp"], h["backend"]["url"] if rt["to"] == "default" else rt["to"])
                    for rt in h.get("routes") or []]
            # the SAME routes in the SAME order: an extra route (say ^/admin/ on id) is a failure
            self.assertEqual(ours, frozen_routes, f"{host}: path routes differ from cloudflared's")
            if not origin.get("httpHostHeader") and "originServerName" not in origin:
                self.assertNotIn("host_header", h["backend"], f"{host}: Host override not in cloudflared")
                if INTENDED.get(name) != "host-sni":
                    self.assertNotIn("tls_server_name", h["backend"], f"{host}: SNI override not in cloudflared")

    def test_access_gated_set(self):
        """The hosts Cloudflare Access gates today (access.tf) are exactly the access_gated ones."""
        gated = {"dw1", "dw2", "dw3", "dw4", "k8s", "hubble", "dsh", "pi", "proxmox", "qnap", "prometheus",
                 "alertmanager", "openbao"}
        ours = {n for n, h in self.reg["hosts"].items() if h["access_gated"]}
        self.assertEqual(ours, gated)


class AutheliaRules(unittest.TestCase):
    """Every `auth: authelia` host has an allow rule for its group FOLLOWED by a deny rule in
    Authelia's access_control, so the global one_factor default never applies to it."""

    def test_rules_match_the_registry(self):
        with open(ROOT / "kubernetes/apps/apps/auth/configuration.yml", encoding="utf-8") as f:
            rules = yaml.safe_load(f)["access_control"]["rules"]
        reg = committed()
        for name, h in reg["hosts"].items():
            if h["auth"] != "authelia":
                continue
            fqdn = render.fqdn(reg, name)
            hits = [(i, r) for i, r in enumerate(rules) if fqdn in (r["domain"] if isinstance(r["domain"], list) else [r["domain"]])]
            self.assertEqual(len(hits), 2, f"{fqdn}: expected an allow and a deny rule, got {hits}")
            (i_allow, allow), (i_deny, deny) = hits
            self.assertLess(i_allow, i_deny)
            self.assertEqual(allow.get("subject"), [f"group:{h['authelia_group']}"], fqdn)
            self.assertEqual(allow["policy"], "one_factor", fqdn)
            self.assertEqual(deny["policy"], "deny", fqdn)
            self.assertNotIn("subject", deny, fqdn)
        listed = {d for r in rules for d in (r["domain"] if isinstance(r["domain"], list) else [r["domain"]])
                  if r.get("policy") == "deny"}
        ours = {render.fqdn(reg, n) for n, h in reg["hosts"].items() if h["auth"] == "authelia"}
        self.assertEqual(listed, ours, "deny rules for hosts that are not authelia hosts in the registry")


class Rendering(unittest.TestCase):
    def setUp(self):
        self.reg = committed()
        self.text = render.render(self.reg)
        self.full = render.render_all(self.reg)  # with every site file: what Caddy serves once every pair is staged

    def test_deterministic(self):
        self.assertEqual(self.text, render.render(committed()))
        self.assertEqual(self.full, render.render_all(committed()))

    def test_committed_caddyfile_is_current(self):
        self.assertEqual(render.OUTPUT.read_text(encoding="utf-8"), self.text,
                         "run `just edge-render` and commit the Caddyfile")
        for name, text in render.render_sites(self.reg).items():
            self.assertEqual((render.OUTPUT.parent / name).read_text(encoding="utf-8"), text,
                             f"run `just edge-render` and commit {name}")

    def site(self, header):
        start = self.full.index(header)
        end = self.full.index("\n}\n", start)
        return self.full[start:end]

    def test_tunnel_listener_has_no_private_or_unknown_backends(self):
        reg = copy.deepcopy(self.reg)
        reg["hosts"]["secret"] = {"exposure": "private", "auth": "native", "access_gated": False, "lan_dns": False,
                                  "backend": {"url": "http://secret.svc:80"}, "smoke": {"status": 200}}
        text = render.render(reg)
        start = text.index("http://:8080 {")
        tunnel = text[start:text.index("\n}\n", start)]
        self.assertNotIn("secret.chifor.me", tunnel)
        self.assertNotIn("secret.svc", tunnel)
        self.assertIn("secret.chifor.me", text[text.index("https://:8443 {"):start])

    def test_direct_listener_strips_cloudflare_headers(self):
        direct = self.site("https://:8443 {")
        self.assertIn("request_header -Cf-*", direct)
        tunnel = self.site("http://:8080 {")
        self.assertNotIn("request_header -Cf-*", tunnel)
        for site in (direct, tunnel):
            for h in render.STRIP_ALWAYS:
                self.assertIn(f"request_header -{h}", site)

    def test_tunnel_client_address_checks_come_first(self):
        tunnel = self.site("http://:8080 {")
        route = tunnel[tunnel.index("\n\troute {") + 1:]
        first = [ln.strip() for ln in route.splitlines()[1:7]]
        self.assertEqual(first, ["respond @unknown_host 404", "respond @cf_client_shape 400", "respond @cf_client_bad 400",
                                 "respond @cf_client_multi 400", "respond @cf_visitor_missing 400",
                                 "redir @cf_visitor_http https://{host}{uri} 308"])

    def test_cf_ip_shape(self):
        import re
        ok = ["203.0.113.7", "2001:db8::7", "::ffff:192.0.2.1", "::1"]
        bad = ["203.0.113.9:443", "fe80::1%eth0", "[2001:db8::1]", "1.2.3.4, 5.6.7.8", "not-an-ip", "1:2", ""]
        for v in ok:
            self.assertTrue(re.match(render.CF_IP_SHAPE, v), v)
        for v in bad:
            self.assertFalse(re.match(render.CF_IP_SHAPE, v), v)

    def test_authelia_runs_before_the_proxy(self):
        direct = self.site("https://:8443 {")
        block = direct[direct.index("handle @h_dsh {"):]
        self.assertLess(block.index("import edge_authelia"), block.index("reverse_proxy"))

    def test_trust_rules_use_the_tcp_peer(self):
        self.assertIn("@not_lan not remote_ip ", self.text)
        self.assertIn("@not_admin not remote_ip ", self.text)
        self.assertNotIn("client_ip ", self.full.replace("{client_ip}", ""))

    def test_source_tiers(self):
        import ipaddress
        lan, admin = render.source_tiers(self.reg)
        inside = lambda ip, nets: any(ipaddress.ip_address(ip) in n for n in nets)  # noqa: E731
        for ip, in_lan, in_admin in [
            ("192.168.0.86", True, True),     # the workstation (DHCP)
            ("192.168.1.200", True, True),    # a DHCP client in the upper half
            ("192.168.50.10", True, True),    # Trusted VLAN
            ("192.168.0.38", True, True),     # the owner's Windows VM, the named exception
            ("192.168.0.8", True, False),     # dev-worker-1: automation
            ("192.168.0.14", True, False),    # ci-runner-1
            ("192.168.0.25", True, False),    # reviewer-2
            ("192.168.0.51", True, False),    # the VIP itself
            ("192.168.0.1", False, False),    # the gateway (NAT loopback)
            ("192.168.0.41", False, False),   # talos-cp1
            ("192.168.0.52", False, False),   # Relay worker SNAT source
            ("192.168.0.53", True, False),    # a free lab static: out of admin before it is allocated
            ("192.168.0.56", True, False),    # reserved for a cloud2 CI runner
            ("192.168.0.57", True, True),     # the first DHCP address
            ("192.168.2.10", False, False),   # Lab VLAN
            ("192.168.60.10", False, False),  # Guest VLAN
            ("8.8.8.8", False, False),
        ]:
            self.assertEqual(inside(ip, lan), in_lan, ip)
            self.assertEqual(inside(ip, admin), in_admin, ip)

    def test_admin_surfaces_use_the_admin_tier(self):
        direct = self.site("https://:8443 {")
        for name, matcher in (("dsh", "@not_admin"), ("dw1", "@not_admin"), ("proxmox", "@not_admin"),
                              ("router", "@not_lan_or_cluster"), ("git", "@not_lan")):
            block = direct[direct.index(f"handle @h_{name} {{"):]
            block = block[:block.index("\n\t\t}\n")]
            self.assertIn(f"respond {matcher} 403", block, name)

    def test_cluster_tier_only_on_the_cluster_access_direct_handlers(self):
        sites = {"chifor.me": self.site("https://:8443 {"),
                 "specpulse.ai": self.site("https://specpulse.ai:8443, https://auth.specpulse.ai:8443 {"),
                 "sandbox.chifor.me": self.site("https://*.c1.sandbox.chifor.me:8444 {")}
        for zone in ("chifor.me", "specpulse.ai"):
            direct = sites[zone]
            self.assertIn("@not_lan_or_cluster not remote_ip ", direct)
            self.assertTrue(direct[direct.index("@not_lan_or_cluster"):].split("\n")[0].endswith(" 10.244.0.0/16"))
        self.assertNotIn("not_lan_or_cluster", sites["sandbox.chifor.me"])  # no cluster_access host in that zone
        for name in sorted(self.reg["hosts"]):
            ident = name.replace("-", "_")
            direct = sites[render.zone_of(self.reg, name)]
            block = direct[direct.index(f"handle @h_{ident} {{"):]
            block = block[:block.index("\n\t\t}\n")]
            self.assertEqual("respond @not_lan_or_cluster 403" in block,
                             name in ("router", "relay", "specpulse-ai", "specpulse-ai-auth"), name)
        for name in ("sso", "git"):
            block = direct[direct.index(f"handle @h_{name} {{"):]
            self.assertNotIn("not_lan_or_cluster", block[:block.index("\n\t\t}\n")])

    def test_tunnel_and_redirect_listeners_know_nothing_of_the_cluster_tier(self):
        self.assertNotIn("not_lan_or_cluster", self.site("http://:8080 {"))
        self.assertNotIn("not_lan_or_cluster", self.site("http://:8081 {"))

    def test_tunnel_router_handler_is_unchanged_by_cluster_access(self):
        def handler(text):
            t = text[text.index("http://:8080 {"):]
            t = t[t.index("handle @h_router {"):]
            return t[:t.index("\n\t\t}\n")]
        reg = committed()
        base = copy.deepcopy(reg)
        for h in base["hosts"].values():
            h.pop("cluster_access", None)
        self.assertEqual(handler(render.render(reg)), handler(render.render(base)))
        self.assertNotIn("not_lan_or_cluster", handler(render.render(reg)))
        # without any cluster_access host, no cluster matcher is written at all
        self.assertNotIn("not_lan_or_cluster", render.render(base))

    def test_admin_include_must_be_inside_the_lan(self):
        reg = raw()
        reg["admin_sources"]["include"].append("10.1.2.0/24")
        self.assertTrue(any("not inside the LAN tier" in e for e in render.validate(reg)))

    def test_each_zone_gets_its_own_direct_site_and_certificate(self):
        reg = zoned(committed())
        zoned(reg, hid="ex-auth", name="auth")
        text = render.render(reg)
        sites = render.render_sites(reg)
        self.assertEqual(set(sites), {"site-certs-example.caddy", "site-specpulse-ai.caddy", "site-sandbox-c1.caddy"})
        site = sites["site-certs-example.caddy"]
        self.assertIn("https://example.net:8443, https://auth.example.net:8443 {\n\ttls /certs-staged/certs-example.pem "
                      "/certs-staged/certs-example.pem\n", site)
        for host in ("example.net", "auth.example.net"):  # the Caddyfile itself has no :8443 site for the zone
            self.assertNotIn(f"https://{host}:8443", text)
        self.assertNotIn("/certs-example/", text + site)  # nor does anything Caddy reads name its mount
        default = text[text.index("https://:8443 {"):]
        default = default[:default.index("\n}\n")]
        self.assertIn("\ttls /certs/tls.crt /certs/tls.key\n", default)
        other = site[site.index("https://example.net:8443"):]
        other = other[:other.index("\n}\n")]
        self.assertNotIn("chifor.me", other)
        for hdr in render.STRIP_ALWAYS + render.STRIP_DIRECT:
            self.assertIn(f"request_header -{hdr}", other)
        self.assertIn("respond @not_lan 403", other)  # tunnel-mode hosts keep the LAN gate on the direct listener

    def test_a_zone_without_hosts_has_no_site(self):
        reg = committed()
        reg["zones"]["example.net"] = {"cert_dir": "/certs-example", "certificate": "example"}
        self.assertEqual(render.render(reg), self.text)
        self.assertEqual(render.render_sites(reg), render.render_sites(committed()))

    def test_unpublished_hosts_are_unknown_on_the_tunnel_listener(self):
        reg = zoned(committed(), publish=False)
        for force in (False, True):
            for default in ("tunnel", "direct"):
                reg["force_tunnel"], reg["edge_default"] = force, default
                text = render.render_all(reg)
                start = text.index("http://:8080 {")
                tunnel = text[start:text.index("\n}\n", start)]
                self.assertNotIn("example.net", tunnel)
                self.assertNotIn("ex-apex.svc", tunnel)
                self.assertNotIn("h_ex_apex", tunnel)
                direct = text[text.index("https://example.net:8443"):]
                direct = direct[:direct.index("\n}\n")]
                self.assertIn("respond @not_lan 403", direct)  # pinned to the tunnel: the LAN gate stays
                redirect = text[text.index("http://:8081 {"):]
                self.assertIn("example.net", redirect[:redirect.index("\n}\n")])

    def test_route_to_404_answers_at_the_edge(self):
        reg = committed()
        reg["hosts"]["router"].update(routes=[{"match": {"path_regexp": "(?i)^/healthz(/.*)?$"}, "to": "404"}],
                                      routes_default="backend")
        body = "\n".join(render._host_body(reg, "router", "direct", None))
        block = body[body.index("handle @rt_router_0 {"):]
        block = block[:block.index("\t\t\t\t}")]
        self.assertIn("respond 404", block)
        self.assertNotIn("reverse_proxy", block)
        rest = body[body.index("handle {"):]
        self.assertIn("reverse_proxy http://llm-router", rest)

    def test_forwarded_port_on_every_proxy_of_the_host(self):
        reg = committed()
        reg["hosts"]["id"]["backend"]["forwarded_port"] = True
        body = "\n".join(render._host_body(reg, "id", "direct", None))
        self.assertEqual(body.count("reverse_proxy"), body.count("header_up X-Forwarded-Port 443"))
        self.assertGreater(body.count("reverse_proxy"), 1)
        self.assertNotIn("X-Forwarded-Port", "\n".join(render._host_body(committed(), "id", "direct", None)))

    def test_no_store_comes_first_and_replaces_the_upstreams_own(self):
        # first in the host's route, before the source and path refusals, so the edge's own 403 and 404 carry it;
        # `>` (deferred, replacing) overwrites an upstream's own Cache-Control, a cacheable one included
        for hid in ("specpulse-ai", "specpulse-ai-auth"):
            body = render._host_body(self.reg, hid, "direct", None)
            self.assertEqual(body[1], '\t\t\t\theader >Cache-Control "no-store"', hid)
            self.assertEqual(sum("Cache-Control" in ln for ln in body), 1, hid)
        hosts = [h for h, v in self.reg["hosts"].items() if v["backend"].get("no_store")]
        self.assertEqual(sorted(hosts), ["specpulse-ai", "specpulse-ai-auth"])
        self.assertNotIn("Cache-Control", "\n".join(render._host_body(self.reg, "router", "direct", None)))

    def test_log_redaction(self):
        # twice each: the site access logs AND the default logger, which carries http.log.error
        for h in render.LOG_REDACT:
            self.assertGreaterEqual(self.text.count(f"request>headers>{h} delete"), 2, h)
        self.assertIn("\tlog default {", self.text)
        # sign-in data: the previous and next URLs (query included) and the session cookies
        for field in ("request>headers>Referer", "resp_headers>Location", "request>headers>Cookie",
                      "resp_headers>Set-Cookie"):
            self.assertIn(field, render.LOG_DELETE)
            self.assertEqual(self.text.count(f"\t\t\t\t{field} delete\n"), 2, field)
        self.assertNotIn("log_credentials", self.text)

    def test_https_upstreams_send_the_public_host(self):
        direct = self.site("https://:8443 {")
        for name in ("dw1", "proxmox", "qnap", "openbao"):
            block = direct[direct.index(f"handle @h_{name} {{"):]
            block = block[:block.index("\n\t\t}\n")]
            self.assertIn("header_up Host {host}", block, name)

    def test_sidecar_metrics_have_a_prometheus_content_type(self):
        # Prometheus 3 refuses a blank Content-Type ("non-compliant scrape target"): seen live on
        # 2026-10-27, both sidecar targets down while Caddy's own /metrics was up.
        block = self.text[self.text.index("http://:9180 {"):]
        for path in ("/reloader-metrics", "/probe-metrics"):
            handler = block[block.index(f"handle {path} {{"):]
            handler = handler[:handler.index("\n\t\t}")]
            self.assertIn(f'header Content-Type "{render.PROM_TEXT}"', handler, path)
            self.assertLess(handler.index("header Content-Type"), handler.index("file_server"), path)

    def test_metrics_are_bounded(self):
        # no per-host labels: on a TLS server Caddy would label any Host a WAN client sends
        glob = self.text[:self.text.index("\n}\n")]
        self.assertIn("\n\tmetrics\n", glob)
        self.assertNotIn("per_host", self.text)
        self.assertNotIn("observe_catchall_hosts", self.text)

    def test_forward_auth_gets_the_canonical_client(self):
        snippet = self.text[self.text.index("(edge_authelia) {"):]
        snippet = snippet[:snippet.index("\n}\n")]
        self.assertIn("header_up CF-Connecting-IP {client_ip}", snippet)


class AvailabilityTests(unittest.TestCase):
    def test_only_eligible_hosts(self):
        actual = committed()
        self.assertEqual({name for name, h in actual["hosts"].items() if h.get("unavailable_page")},
                         {"specpulse", "specpulse-ai", "specpulse-ai-auth"})
        for patch in ({"unavailable_page": True}, {"unavailable_page": "unknown"}, {"auth": "none"},
                      {"access_gated": True}, {"restricted_paths": [{"path_regexp": "^/a", "exposure": "private"}]},
                      {"backend": {"respond": "ok"}}):
            reg = raw()
            reg["hosts"]["specpulse-ai"].update(patch)
            self.assertTrue(any("unavailable_page" in s for s in render.validate(reg)), patch)
        plain = copy.deepcopy(actual)
        for h in plain["hosts"].values():
            h.pop("unavailable_page", None)
        for name, h in actual["hosts"].items():
            if not h.get("unavailable_page"):
                for side in ("direct", "tunnel"):
                    self.assertEqual(render._host_body(actual, name, side, None),
                                     render._host_body(plain, name, side, None))

    def test_identity_role_survives_record_or_id_rename(self):
        reg = committed()
        auth = reg["hosts"]["specpulse-ai-auth"]
        reg["hosts"]["renamed"] = dict(auth)
        auth["name"] = "accounts"
        self.assertTrue(render._identity_host(reg, "renamed"))
        self.assertTrue(render._identity_host(reg, "specpulse-ai-auth"))
        self.assertFalse(render._identity_host(reg, "specpulse-ai"))

    def test_page_bytes_and_sources(self):
        root = render.OUTPUT.parent / "pages"
        manifest = json.loads((root / "SOURCES").read_text())
        self.assertRegex(manifest["commit"], "^[a-f0-9]{40}$")
        self.assertEqual(set(manifest["sha256"]), {"maintenance.html", "unavailable.html", "navigation-cases.json"})
        self.assertEqual({p.name for p in root.iterdir()}, {"SOURCES", *manifest["sha256"]})
        config = render.render(committed())
        for name, digest in manifest["sha256"].items():
            data = (root / name).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
            if name.endswith(".html"):
                embedded = "\n".join("\t" + line if line else "" for line in data.decode().split("\n"))
                self.assertIn(embedded, config)
                style, = re.findall(b"<style>(.*?)</style>", data, re.S)
                self.assertIn("sha256-" + base64.b64encode(hashlib.sha256(style).digest()).decode(), config)

    def test_marker_projection(self):
        import shutil
        import subprocess
        import tempfile

        folder = render.OUTPUT.parent
        target = yaml.safe_load((folder / "maintenance.yaml").read_text())
        self.assertEqual((target["metadata"]["namespace"], target["metadata"]["name"]), ("edge", "edge-maintenance"))
        render.check_markers(committed(), target)
        pod = yaml.safe_load((folder / "daemonset.yaml").read_text())["spec"]["template"]["spec"]
        volume, = [v for v in pod["volumes"] if v.get("configMap", {}).get("name") == "edge-maintenance"]
        self.assertEqual(volume["configMap"], {"name": "edge-maintenance", "optional": True})
        caddy, = [c for c in pod["containers"] if c["name"] == "caddy"]
        mount, = [m for m in caddy["volumeMounts"] if m["name"] == volume["name"]]
        self.assertEqual(mount, {"name": volume["name"], "mountPath": "/etc/edge-maintenance", "readOnly": True})
        cmd = ["kustomize", "build"] if shutil.which("kustomize") else ["kubectl", "kustomize"]
        if not shutil.which(cmd[0]):
            self.skipTest("local Kustomize comparison needs kustomize or kubectl")

        with tempfile.TemporaryDirectory() as tmp:
            tree = shutil.copytree(folder, pathlib.Path(tmp) / "proxy")

            def build():
                resources = list(yaml.safe_load_all(subprocess.check_output([*cmd, str(tree)])))
                cm, = [d for d in resources if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "edge-maintenance"]
                self.assertEqual(cm["metadata"]["namespace"], "edge")
                ds, = [d for d in resources if d["kind"] == "DaemonSet"]
                return ds["spec"]["template"], cm.get("data") or {}

            before, keys = build()
            target["data"] = {} if keys else {"specpulse-ai": ""}
            (tree / "maintenance.yaml").write_text(yaml.safe_dump(target))
            after, changed = build()
            self.assertNotEqual(keys, changed)
            self.assertEqual(before, after)

    def test_maintenance_keys(self):
        for name in ("specpulse", "router", "unknown"):
            with self.assertRaises(render.RegistryError):
                render.check_markers(committed(), {"data": {name: ""}})
        render.check_markers(committed(), {"data": {"specpulse-ai": "", "specpulse-ai-auth": ""}})
        with self.assertRaises(render.RegistryError):
            render.check_markers(committed(), {"binaryData": {"unknown": "eA=="}})


if __name__ == "__main__":
    unittest.main()
