"""Unit tests for scripts/edge/render.py and the edge registry (kubernetes/edge/hostnames.yaml).

    python3 -m unittest scripts.tests.test_edge_render

What Caddy then DOES with the rendered config is tested by scripts/tests/edge_runtime.py (docker).
"""
import base64
import copy
import functools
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
    # new (2026-12-30): Tracerig's demo console, private LAN admin tier behind Authelia; never in the tunnel.
    "tracerig": "new",
    # new (2026-12-31, owner decisions): the NIBE heat-pump app, with its own Keycloak login; cloudflared routes it to
    # the proxy's tunnel listener. No Access (owner decision 2027-01-01): an allowlist of its paths, as specpulse-ai.
    # Not in the October fixture.
    "nibe": "new",
}
# Path routes added to a frozen host after the frozen routing, each with its reason. cloudflared.yaml carries the same
# rules today (Parity.test_id_routes_match_todays_connector).
ROUTES_ADDED = {
    # 2026-12-31: realm nibe (apps/keycloak/realm-nibe.json), the NIBE heat-pump app's own login.
    "id": [("^/realms/nibe(/|$)", "http://keycloak.keycloak.svc.cluster.local:80")],
}
# Backends renumbered after the frozen routing: C1 (2026-12-30) moves dev-worker-1..4 to the Lab VLAN 3 at the same
# host number, one batch at a time, so each dw terminal's backend is its frozen Home address until its worker moves,
# then its Lab address, and nothing else (docs/runbooks/edge-ingress.md, "Renumbering a guest that has a guest
# record"). Which of the two it is follows the worker's guest record in gateway.yaml (Parity.test_renumbered_backend_
# follows_its_guest_record), so a backend cannot go back to Home while the record says Lab. After C1's last batch,
# the frozen fixture's four addresses become these and RENUMBERED goes.
RENUMBERED = {
    "dw1": "https://192.168.3.8",
    "dw2": "https://192.168.3.9",
    "dw3": "https://192.168.3.10",
    "dw4": "https://192.168.3.11",
}
GATEWAY = ROOT / "kubernetes/edge/gateway.yaml"
# Backends that moved to the Infra VLAN (C2, docs/runbooks/infra-zone-move.md): the frozen Home backend
# and the Infra one that replaced it. Not a renumber: another host on another subnet.
MOVED_TO_INFRA = {
    "proxmox": ("https://192.168.0.2:8006", "https://192.168.2.3:8006"),  # any cluster member serves the UI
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
    for k in ("cluster_access", "cluster_dns", "agent_access"):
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

    def test_route_max_body_shape(self):
        # a size in KiB or MiB, on a route the app is proxied on; no other key on a route
        msg = "max_body: <n>KiB or <n>MiB, at most 1024MiB, on a proxied route"
        for bad in ("25MB", "25", "0MiB", "25 MiB", 26214400, "1GiB", "25MiB\n", "\n25MiB", "1025MiB", "25000MiB",
                    "1048577KiB", "01MiB"):
            self.assert_rejected(lambda r, v=bad: r["hosts"]["id"]["routes"][0].update(to="default", max_body=v), msg)
        self.assert_rejected(lambda r: r["hosts"]["id"]["routes"][0].update(to="404", max_body="1MiB"), msg)
        for good in ("1KiB", "25MiB", "1024MiB", "1048576KiB"):
            reg = raw()
            reg["hosts"]["id"]["routes"][0].update(to="default", max_body=good)
            self.assertEqual([e for e in render.validate(reg) if "max_body" in e], [], good)
        self.assertEqual(render.route_max_body_bytes("25MiB"), 26214400)
        self.assert_rejected(lambda r: r["hosts"]["id"]["routes"][0].update(body="1MiB"),
                             "{match: {path_regexp}, to[, max_body]}")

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

    def test_keep_no_transform_is_typed_and_needs_no_store(self):
        reg = raw()
        reg["hosts"]["specpulse-ai"]["backend"]["keep_no_transform"] = "yes"
        self.assert_rejected(reg, "keep_no_transform: must be a bool")
        reg = raw()
        reg["hosts"]["router"]["backend"]["keep_no_transform"] = True
        self.assert_rejected(reg, "keep_no_transform: needs no_store")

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
# Workbricks rule 12: on an App host, worker-src resolves to 'none' on every answer, the edge's own included. An
# answer with no policy gets APP_POLICY, and every answer gets WORKER_POLICY as a field of its own (a browser enforces
# every field, so it only tightens whatever policy the answer has)
APP_POLICY = '"default-src \'none\'"'
WORKER_POLICY = '"worker-src \'none\'"'
# the edge's own answers on an App host: both, set (no policy before them) and added
OWN_POLICIES = [f"header Content-Security-Policy {APP_POLICY}", f"header +Content-Security-Policy {WORKER_POLICY}"]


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
        # lan_dns is off since 2026-12-30: the UniFi controller refuses the wildcard CNAME (HTTP 400).
        self.assertEqual((h["exposure"], h["publish"], h["auth"], h["access_gated"], h["lan_dns"]),
                         ("private", False, "native", False, False))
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
        # the agent tier's bare 403 (none while that tier is closed), then the host's deferred Set-Cookie and
        # Clear-Site-Data removals (they cover a 101, which header_down does not) and its two policy fields, the admin
        # tier only, then the router, with both cookie removals inside its reverse_proxy block
        block = site[site.index("handle @h_sandbox_c1_apps {"):]
        block = block[:block.index("\n\t\t}\n")]
        agents = ["\t\t\t\trespond @agent 403"] if reg["agent_sources"] else []
        self.assertEqual(block.split("\n")[1:13 + len(agents)], [
            "\t\t\troute {", *agents, "\t\t\t\theader -Set-Cookie", "\t\t\t\theader -Clear-Site-Data",
            "\t\t\t\theader {", f"\t\t\t\t\t+Content-Security-Policy {WORKER_POLICY}", "\t\t\t\t\tdefer",
            "\t\t\t\t}", f"\t\t\t\theader ?Content-Security-Policy {APP_POLICY}", "\t\t\t\trespond @not_admin 403",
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
        # worker through a sibling frame, so every answer there carries one, whoever wrote it, and worker-src 'none'
        # holds under whatever policy the router sends. One named exception: the agent tier's bare 403, to addresses no
        # App page is ever served to (AgentTier.test_every_refusal_is_the_same_bare_403)
        reg = committed()
        text, site = render.render(reg), render.render_sites(reg)["site-sandbox-c1.caddy"]
        # in the host's route, ahead of the edge's 403 and the router, both deferred: the default, set only on an
        # answer with none (the router's own is kept), and worker-src 'none' added as a field of its own. The `+`
        # comes first: the last deferred op wraps the answer innermost and runs first, so the `?` still sees an
        # answer without a policy, and a `?` in the same block would make the add conditional too
        lines = site[site.index("handle @h_sandbox_c1_apps {"):].split("\n")
        add = lines.index(f"\t\t\t\t\t+Content-Security-Policy {WORKER_POLICY}")
        self.assertEqual(lines[add - 1:add + 4], [
            "\t\t\t\theader {", f"\t\t\t\t\t+Content-Security-Policy {WORKER_POLICY}", "\t\t\t\t\tdefer",
            "\t\t\t\t}", f"\t\t\t\theader ?Content-Security-Policy {APP_POLICY}"])
        self.assertLess(add, lines.index("\t\t\t\trespond @not_admin 403"))
        # a failed request (the router down) skips the route's header ops: the site's error route, for every status
        # (no status list: reverse_proxy's 502, 503 and 504 among them), answers it with the error's status, both
        # policy fields and no Server, after logging the failure as the base site does
        errors = site[site.index("\thandle_errors {\n"):]
        errors = errors[:errors.index("\n\t}\n")]
        self.assertTrue(errors.endswith("\n".join([
            "\t\t\tlog_append upstream_target {http.reverse_proxy.upstream.hostport}", "\t\t\theader -Server",
            *(f"\t\t\t{op}" for op in OWN_POLICIES), '\t\t\trespond "{err.status_code}"', "\t\t}"])), errors)
        self.assertIn("\t\t\tmap {err.message} {edge_failure} {\n", errors)
        self.assertNotIn("handle_errors 5", site)
        # the site's own fallback, and the catch-all's, which answers the zone's names until their pair is active and
        # every other name under the apps domain (its base, two labels down)
        fallback = "".join(f"\t\t\t{op}\n" for op in OWN_POLICIES)
        fallback = f"\t\thandle {{\n{fallback}\t\t\trespond 404\n\t\t}}\n\t}}\n}}\n"
        self.assertIn(fallback, site)
        catch_all = text[text.index("\nhttps://:8443 {\n"):]
        self.assertIn(fallback, catch_all[:catch_all.index("\n}\n") + 3])
        # the redirect listener: its first handlers, ahead of its 404, 403 and 308, on every name at or under the apps
        # domain (its base and any depth, as on :8443), not only the registered App hosts
        redirect = text[text.index("http://:8081 {"):]
        redirect = redirect[:redirect.index("\n}\n")]
        self.assertIn("\n\t@app_hosts vars_regexp {http.request.host} `(?i)^(.+\\.)?(sandbox\\.chifor\\.me)\\.?$`\n",
                      redirect)
        self.assertIn("\n\troute {\n" + "".join(f"\t\t{op.replace('header ', 'header @app_hosts ')}\n"
                                                 for op in OWN_POLICIES) + "\t\trespond @unknown_host 404\n", redirect)
        # no other host gets the default, the added field or an error route for every status
        full = render.render_all(reg)
        self.assertEqual(full.count("header ?Content-Security-Policy"), 1)
        self.assertEqual(full.count(f"\t+Content-Security-Policy {WORKER_POLICY}"), 1)
        self.assertEqual(full.count("\thandle_errors {\n"), 1)
        self.assertEqual(full.count("@app_hosts"), 3)

    def test_the_redirect_listener_knows_every_name_of_the_apps_domain(self):
        # the matcher, as Caddy's RE2 reads it (this pattern means the same in Python's re): the domain's base and
        # every depth under it, in any case, with or without the root's dot; never a lookalike or another zone
        text = render.render(committed())
        line = [ln for ln in text.splitlines() if ln.startswith("\t@app_hosts ")]
        self.assertEqual(len(line), 1)
        self.assertIn("\t@app_hosts vars_regexp {http.request.host} `", line[0])
        pattern = re.compile(line[0].split("`")[1])
        for name in ("sandbox.chifor.me", "c1.sandbox.chifor.me", "app1.c1.sandbox.chifor.me",
                     "a.b.c1.sandbox.chifor.me", "APP1.C1.Sandbox.Chifor.Me", "app1.c1.sandbox.chifor.me."):
            self.assertTrue(pattern.search(name), name)
        for name in ("router.chifor.me", "chifor.me", "xsandbox.chifor.me", "sandbox.chifor.me.example.net",
                     "sandbox-chifor.me", "c1.sandbox.chifor.mex", ""):
            self.assertFalse(pattern.search(name), name)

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
        import contextlib
        import io
        from unittest import mock
        import smoke
        asked = []

        def check(vip, fqdn, *_, **__):
            asked.append(fqdn)
            return True, ""
        with mock.patch.object(smoke, "check", check), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(smoke.main(["--host", SANDBOX]), 0)
        self.assertEqual(asked, ["edge-smoke.c1.sandbox.chifor.me", "edge-smoke-unknown.chifor.me"])
        self.assertEqual(committed()["hosts"][SANDBOX]["smoke"], {"status_any": [404, 502]})


PROXY = ROOT / "kubernetes/apps/apps/edge/proxy"
APPS_VIP = "192.168.2.53"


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
        # 404 with both policy fields, as every answer the edge writes on an App host (rule 12), and never proxies or
        # asks Authelia
        start = self.text.index("\nhttps://:8444 {\n")
        block = self.text[start + 1:self.text.index("\n}\n", start) + 2]
        self.assertTrue(block.startswith("https://:8444 {\n\ttls /certs/tls.crt /certs/tls.key\n\timport edge_log\n"),
                        block)
        self.assertIn("\troute {\n\t\theader -Server\n" + "".join(f"\t\t{op}\n" for op in OWN_POLICIES)
                      + "\t\trespond 404\n\t}\n", block)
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
        self.assertEqual(self.reg["vip"], "192.168.2.51")
        reg = raw()
        del reg["apps_vip"]
        self.assertIn("registry: missing key 'apps_vip'", render.validate(reg))
        for bad, fragment in (("192.168.2.51", "apps_vip: must not be the vip"), ("nope", "is not an address"),
                              ("2001:db8::53", "apps_vip: an IPv4 address")):
            reg = raw()
            reg["apps_vip"] = bad
            errors = render.validate(reg)
            self.assertTrue(any(fragment in e for e in errors), (bad, errors))

    def test_an_app_host_is_never_pinned_to_the_vip(self):
        # lan-hosts.json pins its names to the VIP (.51), whose :443 serves no App: an App host is never listed there,
        # a wildcard or not, and with a LAN record (the committed host has none yet: the controller refuses the wildcard)
        reg = apps(committed(), name="c1", lan_dns=True)
        self.assertEqual(render.validate(reg), [])
        doc = json.loads(render.render_lan_hosts(reg))
        self.assertTrue(reg["hosts"]["ex-apps"]["lan_dns"])
        self.assertNotIn("c1.sandbox.chifor.me", doc["hosts"])
        self.assertFalse([h for h in doc["hosts"] if h.endswith(".sandbox.chifor.me")])


class AppsVipCluster(unittest.TestCase):
    """The cluster half of the Apps VIP: MetalLB's Infra pool (edge-infra) holds it and announces it with the VIP, one
    LoadBalancer Service maps its 443 to the apps listener, and only the LAN tier may connect to that listener."""

    def setUp(self):
        self.reg = committed()

    def test_the_infra_pool_holds_both_vips_and_announces_them(self):
        docs = {(d["kind"], d["metadata"]["name"]): d
                for d in manifests(ROOT / "kubernetes/apps/infrastructure/metallb-config/pool.yaml")}
        self.assertEqual(self.reg["vip"], "192.168.2.51")
        pool = docs[("IPAddressPool", "edge-infra")]
        self.assertEqual(pool["spec"]["addresses"], [f"{self.reg['vip']}/32", f"{self.reg['apps_vip']}/32"])
        self.assertIs(pool["spec"]["autoAssign"], False)
        # the Home pool (the former VIP, announced by no node since the control planes left Home) does not hold it
        self.assertEqual(docs[("IPAddressPool", "edge")]["spec"]["addresses"], ["192.168.0.51/32"])
        # the L2Advertisement names the pool, not addresses: it announces every address in it, the Apps VIP included,
        # from the Infra control planes only
        adv = docs[("L2Advertisement", "edge-infra")]
        self.assertEqual(adv["spec"]["ipAddressPools"], ["edge-infra"])
        self.assertNotIn("ipAddressPoolSelectors", adv["spec"])
        self.assertEqual(adv["spec"]["nodeSelectors"], [{"matchLabels": {
            "node-role.kubernetes.io/control-plane": "", "ailab.io/net-zone": "infra"}}])
        # no other pool holds either address
        held = [a for (kind, _), d in docs.items() if kind == "IPAddressPool" for a in d["spec"]["addresses"]]
        self.assertEqual(sorted(held), sorted(["192.168.0.51/32", f"{self.reg['vip']}/32", f"{self.reg['apps_vip']}/32"]))

    def test_the_apps_service(self):
        svcs = {d["metadata"]["name"]: d for d in manifests(PROXY / "services.yaml")}
        apps_svc, main = svcs["edge-proxy-apps"], svcs["edge-proxy-infra"]
        self.assertEqual(apps_svc["metadata"]["namespace"], "edge")
        self.assertEqual(apps_svc["metadata"]["annotations"],
                         {"metallb.io/address-pool": "edge-infra", "metallb.io/loadBalancerIPs": self.reg["apps_vip"]})
        self.assertEqual(main["metadata"]["annotations"],
                         {"metallb.io/address-pool": "edge-infra", "metallb.io/loadBalancerIPs": self.reg["vip"]})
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
        self.assertEqual(sorted(lb), ["edge-proxy", "edge-proxy-apps", "edge-proxy-infra"])
        self.assertNotIn(self.reg["apps_vip"], json.dumps([svcs["edge-proxy"], main]))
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
            keep = {"keep_no_transform": True} if hid == "specpulse-ai" else {}  # the app's no-transform is passed on
            self.assertEqual(h["backend"], {"url": url, "forwarded_port": True, "no_store": True, **keep}, hid)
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
                for matcher, target, cache in (
                                        ("handle @h_specpulse_ai {",
                                         "reverse_proxy http://specpulse-hosted.specpulse-hosted.svc.cluster.local:8000 {",
                                         "header >Cache-Control {edge_cache_control}"),
                                        ("handle @h_specpulse_ai_auth {",
                                         "reverse_proxy http://identity.specpulse-hosted.svc.cluster.local:8080 {",
                                         'header >Cache-Control "no-store"')):
                    self.assertEqual(tunnel.count(matcher), 1, (matcher, force, default))
                    block = tunnel[tunnel.index(matcher):]
                    block = block[:block.index("\n\t\t}\n")]
                    self.assertIn(target, block, (matcher, force, default))
                    self.assertIn(cache, block, (matcher, force, default))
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
        self.assertFalse(reg["hosts"]["sandbox-c1-apps"]["lan_dns"])  # off: the controller refuses the wildcard CNAME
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

    def test_renumbered_hosts_are_the_dw_terminals_at_the_same_host_number(self):
        frozen = self.by_host()
        for name, lab in RENUMBERED.items():
            self.assertIn(name, self.reg["hosts"], f"RENUMBERED names {name}, which is not a registry host")
            default = [r for r in frozen[render.fqdn(self.reg, name)] if "path" not in r]
            home = default[0]["service"]
            self.assertTrue(home.startswith("https://192.168.0."), f"{name}: frozen backend {home}")
            self.assertEqual(lab, home.replace("https://192.168.0.", "https://192.168.3.", 1), f"{name}: not the same host number")

    def test_renumbered_backend_follows_its_guest_record(self):
        with open(GATEWAY, encoding="utf-8") as f:
            records = yaml.safe_load(f)["local_dns"]["guest_records"]
        for name in RENUMBERED:
            url = self.reg["hosts"][name]["backend"]["url"]
            self.assertEqual(url, f"https://{records[name + '.lan']}", f"{name}: backend and {name}.lan disagree")

    def test_moved_backends_are_on_infra(self):
        for name, (home, infra) in MOVED_TO_INFRA.items():
            self.assertIn(name, self.reg["hosts"], f"MOVED_TO_INFRA names {name}, which is not a registry host")
            self.assertTrue(home.startswith("https://192.168.0."), f"{name}: frozen backend {home}")
            self.assertTrue(infra.startswith("https://192.168.2."), f"{name}: {infra} is not on the Infra VLAN")

    def test_backends_match(self):
        for host, rules in self.by_host().items():
            if host in DROPPED:
                continue
            name = {render.fqdn(self.reg, n): n for n in self.reg["hosts"]}[host]  # the registry key, e.g. dw1
            h = self.reg["hosts"][name]
            default = [r for r in rules if "path" not in r]
            self.assertEqual(len(default), 1, host)
            want = default[0]["service"]
            if want.startswith("http_status:404"):
                self.assertEqual(h.get("routes_default"), "404", f"{host}: cloudflared answered 404 by default")
            else:
                allowed = [want] + ([RENUMBERED[name]] if name in RENUMBERED else [])
                if name in MOVED_TO_INFRA and MOVED_TO_INFRA[name][0] == want:
                    allowed.append(MOVED_TO_INFRA[name][1])
                self.assertIn(h["backend"]["url"], allowed, f"{host}: backend")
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
            # the SAME routes in the SAME order: an extra route (say ^/admin/ on id) is a failure, unless ROUTES_ADDED
            # lists it
            added = ROUTES_ADDED.get(name, [])
            for r in added:
                self.assertIn(r, ours, f"{host}: ROUTES_ADDED names {r}, which the registry does not route")
            self.assertEqual([r for r in ours if r not in added], frozen_routes, f"{host}: path routes differ from cloudflared's")
            if not origin.get("httpHostHeader") and "originServerName" not in origin:
                self.assertNotIn("host_header", h["backend"], f"{host}: Host override not in cloudflared")
                if INTENDED.get(name) != "host-sni":
                    self.assertNotIn("tls_server_name", h["backend"], f"{host}: SNI override not in cloudflared")

    def test_id_routes_match_todays_connector(self):
        """id.chifor.me's realm allowlist is the same on both paths: the registry's routes (the proxy's listeners) and
        today's cloudflared rules, path by path in the same order, each to Keycloak, the catch-all 404 after them."""
        h = self.reg["hosts"]["id"]
        ours = [(rt["match"]["path_regexp"], h["backend"]["url"]) for rt in h["routes"] if rt["to"] == "default"]
        self.assertEqual(len(ours), len(h["routes"]), "id: a route that is not to the backend")
        rules = [r for r in cloudflared_ingress() if r.get("hostname") == "id.chifor.me"]
        allow = [(r["path"], r["service"]) for r in rules if "path" in r and not r["service"].startswith("http_status")]
        self.assertEqual(allow, ours)
        self.assertEqual(rules[-1], {"hostname": "id.chifor.me", "service": "http_status:404"})
        self.assertEqual(h["routes_default"], "404")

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

    def site(self, header, full=None):
        full = full or self.full
        start = full.index(header)
        end = full.index("\n}\n", start)
        return full[start:end]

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
            ("192.168.0.51", True, False),    # the VIP's number in Home
            ("192.168.0.1", False, False),    # the gateway (NAT loopback)
            ("192.168.0.2", False, False),    # excluded by name, as .3 and .4
            ("192.168.0.3", False, False),
            ("192.168.0.4", False, False),
            ("192.168.0.5", True, False),     # cloud-ci-12, the next lab static: still the LAN tier
            ("192.168.0.41", False, False),   # talos-cp1
            ("192.168.0.52", False, False),   # Relay worker SNAT source
            ("192.168.0.53", True, False),    # reserved, the Apps VIP's host number: out of admin
            ("192.168.0.56", True, False),    # reserved for a cloud2 CI runner
            ("192.168.0.57", True, True),     # the first DHCP address
            ("192.168.2.10", False, False),   # VLAN 2 (Infra): not admitted
            ("192.168.2.2", False, False),    # ai-node1: the SNAT source of its agent VMs, the agent tier and not the LAN tier
            ("192.168.2.3", False, False),    # ai-node2 on Infra
            ("192.168.2.4", False, False),    # ai-node3 on Infra
            ("192.168.2.13", True, False),    # dev-operator on Infra: the LAN tier it has on Home, never admin
            ("192.168.3.8", True, False),     # dev-worker-1 on Lab (VLAN 3, C1): the LAN tier, never admin
            ("192.168.3.14", True, False),    # ci-runner-1 on Lab
            ("192.168.3.24", True, False),    # reviewer-1 on Lab
            ("192.168.3.1", True, False),     # Lab's gateway
            ("192.168.3.250", True, False),   # Lab's DHCP pool
            ("192.168.60.10", False, False),  # Guest VLAN
            ("8.8.8.8", False, False),
        ]:
            self.assertEqual(inside(ip, lan), in_lan, ip)
            self.assertEqual(inside(ip, admin), in_admin, ip)

    def test_admin_surfaces_use_the_admin_tier(self):
        for state, router, git in (("whole", "@not_lan_or_cluster_or_agent", "@not_lan_or_agent"),
                                   ("closed", "@not_lan_or_cluster", "@not_lan")):
            direct = self.site("https://:8443 {", render.render_all(with_agent_tier(state)))
            for name, matcher in (("dsh", "@not_admin"), ("dw1", "@not_admin"), ("proxmox", "@not_admin"),
                                  ("router", router), ("relay", router), ("git", git), ("sso", "@not_lan")):
                block = direct[direct.index(f"handle @h_{name} {{"):]
                block = block[:block.index("\n\t\t}\n")]
                self.assertIn(f"respond {matcher} 403", block, (state, name))

    def test_cluster_tier_only_on_the_cluster_access_direct_handlers(self):
        # the matcher of each tier combination the site's hosts use: router and relay admit the cluster tier, and the
        # agent tier while it is whole; the specpulse.ai names the cluster tier only. The pod CIDR follows the LAN.
        agents = " ".join(f"{ip}/32" for ip in AGENT_SOURCES)
        for state, base, tail, unused in (
                ("whole", "@not_lan_or_cluster_or_agent", f" 10.244.0.0/16 {agents}", "@not_lan_or_cluster"),
                ("closed", "@not_lan_or_cluster", " 10.244.0.0/16", "@not_lan_or_cluster_or_agent")):
            reg = with_agent_tier(state)
            full = render.render_all(reg)
            sites = {"chifor.me": self.site("https://:8443 {", full),
                     "specpulse.ai": self.site("https://specpulse.ai:8443, https://auth.specpulse.ai:8443 {", full),
                     "sandbox.chifor.me": self.site("https://*.c1.sandbox.chifor.me:8444 {", full)}
            for zone, matcher, end in (("chifor.me", base, tail), ("specpulse.ai", "@not_lan_or_cluster", " 10.244.0.0/16")):
                line = next(ln for ln in sites[zone].splitlines() if ln.startswith(f"\t{matcher} not remote_ip "))
                self.assertTrue(line.endswith(end), (state, line[-80:]))
            self.assertNotIn(f"\t{unused} not remote_ip", sites["chifor.me"])  # no host of the base site uses it
            self.assertNotIn("not_lan_or_cluster", sites["sandbox.chifor.me"])  # no cluster_access host in that zone
            for name in sorted(reg["hosts"]):
                direct = sites[render.zone_of(reg, name)]
                block = direct[direct.index(f"handle @h_{name.replace('-', '_')} {{"):]
                block = block[:block.index("\n\t\t}\n")]
                self.assertEqual(bool(re.search(r"respond @not_lan_or_cluster(_or_agent)? 403", block)),
                                 name in ("router", "relay", "specpulse-ai", "specpulse-ai-auth"), (state, name))
                if name in ("sso", "git"):
                    self.assertNotIn("not_lan_or_cluster", block)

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

    def test_a_trusted_network_is_out_of_admin_unless_it_is_an_admin_network(self):
        import ipaddress
        errors = lambda mutate: (lambda r: (mutate(r), render.validate(r))[1])(raw())  # noqa: E731
        # the committed Lab network: in the LAN tier, not one address of it admin
        lan, admin = render.source_tiers(committed())
        lab = ipaddress.ip_network("192.168.3.0/24")
        self.assertTrue(any(lab.subnet_of(n) for n in lan))
        self.assertFalse(any(lab.overlaps(n) for n in admin), admin)
        # Lab in trusted_sources.allow with no admin exclusion: refused, and the error names the overlap
        refused = errors(lambda r: r["admin_sources"]["exclude"].remove("192.168.3.0/24"))
        self.assertIn("trusted_sources.allow: 192.168.3.0/24 reaches the admin tier (192.168.3.0/24): add it to "
                      "admin_sources.exclude, or list it in admin_sources.networks if people's devices sit there", refused)
        # so is a partial exclusion, and the error names the part not excluded
        def half(r):
            r["admin_sources"]["exclude"].remove("192.168.3.0/24")
            r["admin_sources"]["exclude"].append("192.168.3.0/25")
        self.assertTrue(any("192.168.3.0/24 reaches the admin tier (192.168.3.128/25)" in e for e in errors(half)))
        # a new trusted network, the same rule
        self.assertTrue(any("192.168.60.0/24 reaches the admin tier" in e
                            for e in errors(lambda r: r["trusted_sources"]["allow"].append("192.168.60.0/24"))))
        # listing it as an admin network is the explicit way to make its addresses admin
        def people(r):
            r["trusted_sources"]["allow"].append("192.168.60.0/24")
            r["admin_sources"]["networks"].append("192.168.60.0/24")
        self.assertEqual(errors(people), [])
        # a network wholly in trusted_sources.exclude is not in the LAN tier, so it reaches nothing
        def dropped(r):
            r["trusted_sources"]["allow"].append("192.168.60.0/24")
            r["trusted_sources"]["exclude"].append("192.168.60.0/24")
        self.assertEqual(errors(dropped), [])
        # an address named in include is an explicit admin source, but never on Lab (test_no_lab_address_is_ever_admin)
        self.assertIn("admin_sources.include: 192.168.3.38/32 overlaps 192.168.3.0/24 (the Lab VLAN 3, the untrusted "
                      "guests), which is never an admin source",
                      errors(lambda r: r["admin_sources"]["include"].append("192.168.3.38/32")))
        # without the admin networks the existing networks are refused: the list is what makes them admin
        self.assertTrue(any("192.168.0.0/23 reaches the admin tier" in e
                            for e in errors(lambda r: r["admin_sources"]["networks"].remove("192.168.0.0/23"))))
        # an admin network must be an allow entry as written, and listed once; the key is required
        self.assertIn("admin_sources.networks: 192.168.50.0/25 is not an entry of trusted_sources.allow",
                      errors(lambda r: r["admin_sources"]["networks"].append("192.168.50.0/25")))
        self.assertIn("admin_sources.networks: a network is listed twice",
                      errors(lambda r: r["admin_sources"]["networks"].append("192.168.50.0/24")))
        self.assertIn("admin_sources: needs exactly exclude, include and networks",
                      errors(lambda r: r["admin_sources"].pop("networks")))

    def test_no_lab_address_is_ever_admin(self):
        # No Lab address is admin (192.168.3.0/24, C1): no admin_sources.include and no admin_sources.networks entry
        # overlaps it.
        errors = lambda mutate: (lambda r: (mutate(r), render.validate(r))[1])(raw())  # noqa: E731
        never = "overlaps 192.168.3.0/24 (the Lab VLAN 3, the untrusted guests), which is never an admin source"
        for include in ("192.168.3.0/24", "192.168.3.24/32", "192.168.3.128/25", "192.168.2.0/23"):
            with self.subTest(include=include):
                self.assertIn(f"admin_sources.include: {include} {never}",
                              errors(lambda r: r["admin_sources"]["include"].append(include)))
        # Lab as an admin network: refused, and also with its admin exclusion dropped
        self.assertIn(f"admin_sources.networks: 192.168.3.0/24 {never}",
                      errors(lambda r: r["admin_sources"]["networks"].append("192.168.3.0/24")))
        def lab_as_people(r):
            r["admin_sources"]["networks"].append("192.168.3.0/24")
            r["admin_sources"]["exclude"].remove("192.168.3.0/24")
        self.assertIn(f"admin_sources.networks: 192.168.3.0/24 {never}", errors(lab_as_people))
        # an admin network that holds Lab is refused too
        def wide(r):
            r["trusted_sources"]["allow"].append("192.168.2.0/23")
            r["admin_sources"]["networks"].append("192.168.2.0/23")
        self.assertIn(f"admin_sources.networks: 192.168.2.0/23 {never}", errors(wide))
        # a rendered admin tier that reaches Lab is refused
        real = render.source_tiers
        try:
            render.source_tiers = lambda reg, profile=None: (lambda lan, admin: (
                lan, admin + [render.ipaddress.ip_network("192.168.3.64/26")]))(*real(reg, profile))
            self.assertIn("admin_sources: the admin tier reaches 192.168.3.0/24 (the Lab VLAN 3, the untrusted guests): "
                          "192.168.3.64/26", render.validate(raw()))
        finally:
            render.source_tiers = real
        # the committed registry passes, and an include off Lab is not touched by the rule
        self.assertEqual(render.validate(raw()), [])
        self.assertEqual(errors(lambda r: r["admin_sources"]["include"].append("192.168.0.100/32")), [])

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

    def test_a_route_body_cap_holds_on_that_route_alone(self):
        # nibe's history import carries the app's own 25 MiB cap; no other route, and no other host, has a body cap
        routes = self.reg["hosts"]["nibe"]["routes"]
        capped = [(i, r) for i, r in enumerate(routes) if "max_body" in r]
        self.assertEqual(capped, [(capped[0][0], {"match": {"path_regexp": "^/api/settings/history/import$"},
                                                  "to": "default", "max_body": "25MiB"})])
        self.assertEqual([n for n, h in self.reg["hosts"].items() for r in h.get("routes") or [] if "max_body" in r],
                         ["nibe"])
        i = capped[0][0]
        for listener in ("direct", "tunnel"):
            body = "\n".join(render._host_body(self.reg, "nibe", listener, None))
            self.assertEqual(body.count("request_body {"), 1, listener)
            block = body[body.index(f"handle @rt_nibe_{i} {{"):]
            block = block[:block.index("\n\t\t\t\t}")]
            self.assertIn("\t\t\t\t\trequest_body {\n\t\t\t\t\t\tmax_size 25MiB\n\t\t\t\t\t}", block)
            self.assertLess(block.index("request_body"), block.index("reverse_proxy"))
        # the rendered Caddyfile: one cap per listener, nowhere else
        self.assertEqual(self.text.count("request_body {"), 2)
        self.assertEqual(self.text.count("max_size 25MiB"), 2)

    def test_forwarded_port_on_every_proxy_of_the_host(self):
        reg = committed()
        reg["hosts"]["id"]["backend"]["forwarded_port"] = True
        body = "\n".join(render._host_body(reg, "id", "direct", None))
        self.assertEqual(body.count("reverse_proxy"), body.count("header_up X-Forwarded-Port 443"))
        self.assertGreater(body.count("reverse_proxy"), 1)
        self.assertNotIn("X-Forwarded-Port", "\n".join(render._host_body(committed(), "id", "direct", None)))

    def test_no_store_comes_first_and_replaces_the_upstreams_own(self):
        # first in the host's route, before the source and path refusals, so the edge's own 403 and 404 carry it (the
        # agent tier's bare 403 aside, which stands before it while that tier is open);
        # `>` (deferred, replacing) overwrites an upstream's own Cache-Control, a cacheable one included
        agents = ["\t\t\t\trespond @agent 403"] if self.reg["agent_sources"] else []
        for hid in ("specpulse-ai-auth", "nibe"):
            body = render._host_body(self.reg, hid, "direct", None)
            self.assertEqual(body[1:2 + len(agents)], [*agents, '\t\t\t\theader >Cache-Control "no-store"'], hid)
            self.assertEqual(sum("Cache-Control" in ln for ln in body), 1, hid)
        # keep_no_transform: the same place and the same replacement, by one of two values, both no-store
        body = render._host_body(self.reg, "specpulse-ai", "direct", None)
        keep = [f"\t\t\t\t{ln}" for ln in KEEP_NO_TRANSFORM]
        self.assertEqual(body[1:1 + len(agents) + len(keep)], [*agents, *keep])
        self.assertEqual(sum("Cache-Control" in ln for ln in body), 2)
        self.assertEqual([h for h, v in self.reg["hosts"].items() if v["backend"].get("keep_no_transform")], ["specpulse-ai"])
        hosts = [h for h, v in self.reg["hosts"].items() if v["backend"].get("no_store")]
        self.assertEqual(sorted(hosts), ["nibe", "specpulse-ai", "specpulse-ai-auth"])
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

    def test_log_uri_rewrites(self):
        # One multi_regexp filter on request>uri, twice (the site access logs and the default logger), its rules in
        # order: the share path segment, the fallback for deeper encodings, then the query string. No other filter on the
        # field.
        block = ("\t\t\t\trequest>uri multi_regexp {\n"
                 + "".join(f"\t\t\t\t\tregexp `{p}` `{r}`\n" for p, r in render.LOG_URI_REWRITES)
                 + "\t\t\t\t}\n")
        self.assertEqual(self.text.count(block), 2)
        self.assertEqual(self.text.count("request>uri "), 2)
        self.assertEqual([r for _, r in render.LOG_URI_REWRITES], ["/share/REDACTED", "/REDACTED", "?REDACTED"])
        for pattern, _ in render.LOG_URI_REWRITES:
            self.assertNotIn("`", pattern)

        def logged(uri):
            # Caddy applies each rule as Go's ReplaceAllString. These patterns use only what RE2 and Python's re read
            # alike ((?i), groups, alternation, classes, a counted repeat), and the replacements are literal.
            for pattern, replacement in render.LOG_URI_REWRITES:
                uri = re.sub(pattern, lambda _m: replacement, uri)
            return uri

        link = "eyJ2IjoxLCJpYXQiOjE3OTgwMDAwMDAsImV4cCI6MTc5ODAwMzYwMCwiaHJzIjoyNH0" + "_-" + "A" * 41
        for uri, want in (
            (f"/share/{link}", "/share/REDACTED"),
            (f"/share/{link}?download=1", "/share/REDACTED"),
            (f"/share/{link}/", "/share/REDACTED"),
            (f"/share/{link}/x", "/share/REDACTED"),
            (f"/share//{link}", "/share/REDACTED"),
            (f"/share/./{link}", "/share/REDACTED"),
            (f"/share/x/{link}", "/share/REDACTED"),
            (f"/share/={link}", "/share/REDACTED"),
            (f"/Share/{link}", "/share/REDACTED"),
            (f"/SHARE/{link}", "/share/REDACTED"),
            (f"//share/{link}", "//share/REDACTED"),
            (f"/%73hare/{link}", "/share/REDACTED"),
            (f"/%53%48%41%52%45/{link}", "/share/REDACTED"),
            (f"/share%2F{link}", "/share/REDACTED"),
            (f"/%2573hare/{link}", "/share/REDACTED"),
            (f"/%252573hare/{link}", "/share/REDACTED"),
            (f"/share%252F{link}", "/share/REDACTED"),
            (f"http%3A//team%2Fuser@nibe.chifor.me/share/{link}", "http%3A//team%2Fuser@nibe.chifor.me/share/REDACTED"),
            (f"/share/%41{link}", "/share/REDACTED"),
            (f"/./share/{link}", "/./share/REDACTED"),
            (f"/x/../share/{link}", "/x/../share/REDACTED"),
            (f"https://nibe.chifor.me/share/{link}", "https://nibe.chifor.me/share/REDACTED"),
            (f"/share/{'A' * 48}", "/share/REDACTED"),
            # past rule 1 (the hex digits encoded too): the fallback, a %25 and a link-length run
            (f"/%25%37%33hare/{link}", "/REDACTED"),
            (f"/%25%37%33hare/{link}?x=1", "/REDACTED?REDACTED"),
            (f"/%2525%37%33hare%25%32%46{link}", "/REDACTED"),
            (f"/%25%32%46share/{link}", "/REDACTED"),
            (f"/files/{'a' * 48}/100%25.txt", "/REDACTED"),
            # what stays: shorter segments (nibe's own settings routes among them) and other paths; queries as before
            (f"/share/{'A' * 47}", f"/share/{'A' * 47}"),
            ("/share/", "/share/"),
            ("/share", "/share"),
            ("/api/settings/share", "/api/settings/share"),
            ("/api/settings/share/link", "/api/settings/share/link"),
            ("/api/settings/share/revoke", "/api/settings/share/revoke"),
            ("/api/settings/share/download", "/api/settings/share/download"),
            (f"/shared/{link}", f"/shared/{link}"),
            (f"/shares/{link}", f"/shares/{link}"),
            ("http://team%2Fshare%2Fuser@nibe.chifor.me/api/health", "http://team%2Fshare%2Fuser@nibe.chifor.me/api/health"),
            (f"/api/settings/share/link?x={link}", "/api/settings/share/link?REDACTED"),
            ("/x?token=SENTINEL", "/x?REDACTED"),
            ("/files/100%25.txt", "/files/100%25.txt"),
            (f"/files/100%25/{'a' * 47}", f"/files/100%25/{'a' * 47}"),
            (f"/auth/login?next=/share/{link}", "/auth/login?REDACTED"),
            ("/", "/"),
        ):
            with self.subTest(uri=uri):
                self.assertEqual(logged(uri), want)

        # Every path the nibe host's share route admits is written /share/REDACTED (its minimum is the rule's 48).
        share_routes = [r["match"]["path_regexp"] for r in self.reg["hosts"]["nibe"]["routes"]
                        if r["match"].get("path_regexp", "").startswith("^/share/")]
        self.assertEqual(share_routes, ["^/share/[A-Za-z0-9_-]{48,}$"])
        for path in (f"/share/{'A' * 48}", f"/share/{link}", "/share/" + "-_" * 24):
            self.assertRegex(path, share_routes[0])
            self.assertEqual(logged(path), "/share/REDACTED", path)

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


AGENT_SOURCES = ("192.168.2.2", "192.168.2.3", "192.168.2.4")  # ai-node1..3: what an agent VM arrives as (SNAT)
AGENT_HOSTS = ("git", "relay", "router")


def agent_tier_state(reg):
    """The state of the agent tier in a registry. There are two, and an AssertionError says what is wrong with a
    registry that is in neither:
      whole   the three addresses are the agent tier and the three hosts have the flag;
      closed  no address and no flag: the only way to take the tier away once an agent VM exists
              (docs/runbooks/relay-agent-vm-edge-tier.md, "Abort and rollback").
    In both the three addresses stay out of the LAN tier: without that, closing would open."""
    kept = [ip for ip in AGENT_SOURCES if f"{ip}/32" in reg["trusted_sources"]["exclude"]]
    sources = reg["agent_sources"]
    flagged = tuple(sorted(n for n, h in reg["hosts"].items() if h.get("agent_access")))
    if kept == list(AGENT_SOURCES):
        if sources == [f"{ip}/32" for ip in AGENT_SOURCES] and flagged == AGENT_HOSTS:
            return "whole"
        if sources == [] and flagged == ():
            return "closed"
    raise AssertionError(f"the agent tier is neither whole nor closed: agent_sources {sources}, agent_access on "
                         f"{list(flagged)}, out of the LAN tier {kept}")


def with_agent_tier(state, reg=None):
    """`reg` (default: the committed registry) with the agent tier put into `state`. The exclusions stay as they are."""
    reg = committed() if reg is None else reg
    reg["agent_sources"] = [f"{ip}/32" for ip in AGENT_SOURCES] if state == "whole" else []
    for name, h in reg["hosts"].items():
        h.pop("agent_access", None)
        if state == "whole" and name in AGENT_HOSTS:
            h["agent_access"] = True
    return reg


@functools.lru_cache(maxsize=8)
def direct_sites(registry):
    """The rendered :8443 site blocks of a registry (as JSON, so that one rendering answers every question about it)."""
    text = render.render_all(json.loads(registry))
    return [text[m.start():text.index("\n}\n", m.start())] for m in re.finditer(r"^https://.*\{$", text, re.M)]


def direct_answer(reg, name, ip, path="/"):
    """What the rendered direct listener does with a request from `ip` for host `name` before any backend: 403, or
    "served" (it goes on to the host's authentication and backend)."""
    return direct_walk(reg, name, ip, path)[0]


# what backend keep_no_transform renders in place of no_store's one line, indented within the host's route
KEEP_NO_TRANSFORM = ["map {http.response.header.Cache-Control} {edge_cache_control} {",
                     '\t~(?i)(^|[\\s,])no-transform([\\s,]|$) "no-store, no-transform"',
                     '\tdefault "no-store"', "}", "header >Cache-Control {edge_cache_control}"]


def direct_walk(reg, name, ip, path="/"):
    """(answer, before): direct_answer's 403 or "served", and the directives of the site and of the host's route that
    stand before that refusal, the refusals of others aside: what the edge's own 403 carries. A model of the three
    matcher shapes the renderer writes for source trust (`@m not remote_ip <nets>`, `@agent remote_ip <nets>`, and a
    restricted path's `@m_not_admin { path_regexp, not remote_ip }`), read from the rendered text.
    scripts/tests/edge_runtime.py asks the real Caddy the same."""
    import ipaddress
    site = next(s for s in direct_sites(json.dumps(reg)) if f"\t@h_{name.replace('-', '_')} host " in s)
    inside = lambda nets: any(ipaddress.ip_address(ip) in ipaddress.ip_network(n) for n in nets.split())  # noqa: E731
    simple = dict(re.findall(r"^\t(@\w+) not remote_ip (.+)$", site, re.M))
    listed = dict(re.findall(r"^\t(@\w+) remote_ip (.+)$", site, re.M))
    by_path = {m: (rx, nets) for m, rx, nets in
               re.findall(r"^\t(@\w+) \{\n\t\tpath_regexp `(.+)`\n\t\tnot remote_ip (.+)\n\t\}$", site, re.M)}
    before = site[site.index("\n\troute {\n") + len("\n\troute {\n"):]  # the site's own directives, ahead of every host
    before = [ln.strip() for ln in before[:before.index("\t\thandle ")].splitlines()]
    block = site[site.index(f"\t\thandle @h_{name.replace('-', '_')} {{"):]
    for line in block[:block.index("\n\t\t}\n")].splitlines()[2:]:  # after `handle ... {` and `route {`
        m = re.fullmatch(r"\s*respond (@\w+) 403", line)
        if not m:
            if not re.fullmatch(r"\s*respond @\w+ 404", line):
                before.append(line.strip())
            continue
        matcher = m.group(1)
        if matcher not in simple and matcher not in listed and matcher not in by_path:
            raise AssertionError(f"{name}: {line.strip()} names a matcher of no known shape in its site")
        if matcher in simple and not inside(simple[matcher]) or matcher in listed and inside(listed[matcher]):
            return 403, before
        if matcher in by_path:
            rx, nets = by_path[matcher]
            if re.search(rx, path) and not inside(nets):
                return 403, before
    return "served", before


class AgentTier(unittest.TestCase):
    """S20d of the relay VM provider plan: the Proxmox hosts' addresses leave the LAN tier and become the agent tier,
    admitted only on relay, git and router (docs/runbooks/relay-agent-vm-edge-tier.md). The committed registry is in
    one of two states (agent_tier_state); every test here sets the state it is about, so both are tested whichever
    is committed."""

    def assert_rejected(self, mutate, fragment):
        reg = with_agent_tier("whole", raw())
        mutate(reg)
        errors = render.validate(reg)
        self.assertTrue(any(fragment in e for e in errors), f"expected {fragment!r} in {errors}")

    def test_the_registry_as_committed(self):
        self.assertIn(agent_tier_state(committed()), ("whole", "closed"))

    def test_nothing_between_the_two_states(self):
        for state in ("whole", "closed"):
            reg = with_agent_tier(state)
            self.assertEqual(render.validate(reg), [])
            self.assertEqual(agent_tier_state(reg), state)
            for ip in AGENT_SOURCES:  # an address back in the LAN tier: neither state, with the tier or without it
                between = copy.deepcopy(reg)
                between["trusted_sources"]["exclude"].remove(f"{ip}/32")
                self.assertRaises(AssertionError, agent_tier_state, between)

        def differs(state, mutate):
            reg = with_agent_tier(state)
            mutate(reg)
            self.assertRaises(AssertionError, agent_tier_state, reg)
        for name in AGENT_HOSTS:
            differs("whole", lambda r: r["hosts"][name].pop("agent_access"))       # one flag gone
            differs("closed", lambda r: r["hosts"][name].update(agent_access=True))  # one flag left
        for name in sorted(set(committed()["hosts"]) - set(AGENT_HOSTS)):
            differs("whole", lambda r: r["hosts"][name].update(agent_access=True))  # a fourth host
        for ip in AGENT_SOURCES:
            differs("whole", lambda r: r["agent_sources"].remove(f"{ip}/32"))      # one address gone
            differs("closed", lambda r: r["agent_sources"].append(f"{ip}/32"))     # one address left
        differs("whole", lambda r: r["agent_sources"].append("192.168.0.52/32"))   # a fourth address
        differs("whole", lambda r: r.update(agent_sources=[]))                     # the flags without the addresses
        differs("closed", lambda r: r.update(agent_sources=[f"{ip}/32" for ip in AGENT_SOURCES]))  # and the reverse

    def test_closing_the_tier_refuses_the_three_addresses_everywhere(self):
        # what the runbook does once an agent VM exists: the flags and the addresses go, the exclusions stay
        reg, whole = with_agent_tier("closed"), with_agent_tier("whole")
        self.assertEqual(render.validate(reg), [])
        for name in sorted(reg["hosts"]):
            want = "served" if render.effective_mode(reg, name) == "direct" else 403
            for ip in AGENT_SOURCES:
                self.assertEqual(direct_answer(reg, name, ip), want, (ip, name))
            # nobody else notices: the workstation, a dev-worker (the LAN tier), a pod, the gateway's NAT, the internet
            for ip in ("192.168.0.86", "192.168.0.8", "10.244.0.220", "192.168.0.1", "203.0.113.7"):
                self.assertEqual(direct_answer(reg, name, ip), direct_answer(whole, name, ip), (ip, name))
        for name in AGENT_HOSTS:
            self.assertEqual(direct_answer(reg, name, "192.168.0.8"), "served", name)
        self.assertNotIn("_or_agent", render.render_all(reg))
        self.assertNotIn("@agent", render.render_all(reg))  # no matcher without an address, and no line that names it

    def test_every_refusal_is_the_same_bare_403(self):
        # the edge's own refusal is told from a service's 403 by having no header of its own, so an agent source gets it
        # before any header directive: on every host that does not admit the tier, at each position of the two switches,
        # and with each host option that renders such a directive, whether or not the registry uses it there today
        strips = [f"request_header -{hdr}" for hdr in render.STRIP_ALWAYS + render.STRIP_DIRECT]
        refused = 0
        for options in ({}, {"no_store": True, "strip_cookies": True}):
            for default in ("tunnel", "direct"):
                for force in (False, True):
                    reg = with_agent_tier("whole")
                    reg["edge_default"], reg["force_tunnel"] = default, force
                    for h in reg["hosts"].values():
                        h["backend"].update(options)
                    carries = {}
                    for name in sorted(reg["hosts"]):
                        for ip in AGENT_SOURCES:
                            answer, before = direct_walk(reg, name, ip)
                            admitted = name in AGENT_HOSTS or render.effective_mode(reg, name) == "direct"
                            self.assertEqual(answer, "served" if admitted else 403, (name, ip, default, force))
                            refused += not admitted
                            # the site's own directives, on every answer: they only take headers away
                            if not admitted and before != [*strips, "header -Server"]:
                                carries[name] = before[len(strips) + 1:]
                    self.assertEqual(carries, {}, (sorted(options), default, force))
        self.assertGreater(refused, 300)

    def test_the_line_is_written_only_where_a_host_sets_headers_first(self):
        # the four hosts of today, each site's matcher once and only where a line names it; the rest of every rendered
        # file is byte for byte what it is without the tier
        reg, closed = with_agent_tier("whole"), with_agent_tier("closed")
        first = "\t\t\t\trespond @agent 403"
        with_line = {n for n in reg["hosts"] if first in render._host_body(reg, n, "direct", None)}
        self.assertEqual(with_line, {"specpulse-ai", "specpulse-ai-auth", "sandbox-c1-apps", "nibe"})
        for name in reg["hosts"]:
            body, plain = (render._host_body(r, name, "direct", None) for r in (reg, closed))
            if name in with_line:
                self.assertEqual(body, [plain[0], first, *plain[1:]], name)
            elif name not in AGENT_HOSTS:
                self.assertEqual(body, plain, name)
            self.assertNotIn(first, render._host_body(reg, name, "tunnel", None), name)
        matcher = "\t@agent remote_ip " + " ".join(f"{ip}/32" for ip in AGENT_SOURCES)
        for file, text in render.render_sites(reg).items():
            lines = text.splitlines()
            self.assertEqual(lines.count(matcher), 1, file)
            self.assertEqual("\n".join(ln for ln in lines if "@agent" not in ln),
                             "\n".join(render.render_sites(closed)[file].splitlines()), file)
        # the default zone's site: nibe (no_store) has the line, and the site the matcher, once each; only the direct
        # listener's site
        text = render.render(reg)
        direct = text[text.index("https://:8443 {"):text.index("http://:8080 {")]
        self.assertEqual((direct.count(matcher + "\n"), direct.count(first + "\n"), text.count("@agent")), (1, 1, 2))
        # a second host of that zone with such an option: its line too, the site's matcher still once
        reg["hosts"]["grafana"]["backend"]["no_store"] = True
        text = render.render(reg)
        direct = text[text.index("https://:8443 {"):text.index("http://:8080 {")]
        self.assertEqual((direct.count(matcher + "\n"), direct.count(first + "\n"), text.count("@agent")), (1, 2, 3))
        # ... and neither once those hosts serve every source, nor for a host that admits the tier
        reg["hosts"]["grafana"]["edge"] = "direct"
        reg["hosts"]["nibe"]["edge"] = "direct"
        reg["hosts"]["relay"]["backend"]["no_store"] = True
        self.assertNotIn("@agent", render.render(reg))

    def test_every_other_refusal_carries_the_hosts_headers(self):
        # who is refused, and with which headers, is as it was for everybody else: a dev-worker, a pod, the gateway's
        # NAT and the internet, with the tier open and closed; and for an agent source while the tier is closed
        no_store = ['header >Cache-Control "no-store"']
        policy = ["header -Set-Cookie", "header -Clear-Site-Data", "header {",
                  f"+Content-Security-Policy {WORKER_POLICY}", "defer", "}",
                  f"header ?Content-Security-Policy {APP_POLICY}"]
        keep = [ln.strip() for ln in KEEP_NO_TRANSFORM]
        own = {"specpulse-ai": keep, "specpulse-ai-auth": no_store, "sandbox-c1-apps": policy, "nibe": no_store}
        site = len(render.STRIP_ALWAYS + render.STRIP_DIRECT) + 1
        for state, more in (("whole", ()), ("closed", AGENT_SOURCES)):
            reg = with_agent_tier(state)
            seen = set()
            for name in sorted(reg["hosts"]):
                for ip in ("192.168.0.8", "10.244.0.220", "192.168.0.1", "203.0.113.7", *more):
                    answer, before = direct_walk(reg, name, ip)
                    if answer == 403:
                        seen.add(name)
                        self.assertEqual(before[site:], own.get(name, []), (state, name, ip))
            self.assertLessEqual(set(own), seen, state)

    def test_agent_sources_are_the_proxmox_hosts(self):
        inventory = yaml.safe_load((ROOT / "inventory/hosts.yml").read_text(encoding="utf-8"))
        nodes = inventory["all"]["children"]["pve_nodes"]["hosts"]
        # What the hosts' table gives an agent's packet, not `ansible_host` (scripts/relay_agent_outer_filter.py, LAN_ADDRESS).
        self.assertEqual(sorted(h["relay_agent_lan_address"] for h in nodes.values()), list(AGENT_SOURCES))

    def test_an_excluded_address_that_is_no_agent_source_is_refused_everywhere(self):
        # out of the LAN tier and in no other one: the gateway, every node of the cluster, and whatever else the registry excludes
        reg = with_agent_tier("whole")
        excluded = {str(ip) for net in reg["trusted_sources"]["exclude"] for ip in ipaddress.ip_network(net)} - set(AGENT_SOURCES)
        self.assertGreater(len(excluded), 10)
        for name in sorted(reg["hosts"]):
            want = "served" if render.effective_mode(reg, name) == "direct" else 403
            for ip in sorted(excluded):
                self.assertEqual(direct_answer(reg, name, ip), want, (ip, name))

    def test_admitted_on_the_three_hosts(self):
        reg = with_agent_tier("whole")
        for ip in AGENT_SOURCES:
            for name in AGENT_HOSTS:
                self.assertEqual(direct_answer(reg, name, ip), "served", (ip, name))

    def test_refused_everywhere_else(self):
        # every other host of the committed registry is tunnel-mode or private, except the direct canary
        reg = with_agent_tier("whole")
        for name in sorted(reg["hosts"]):
            want = "served" if name in AGENT_HOSTS or render.effective_mode(reg, name) == "direct" else 403
            for ip in AGENT_SOURCES:
                self.assertEqual(direct_answer(reg, name, ip), want, (ip, name))
        self.assertEqual([n for n in reg["hosts"] if render.effective_mode(reg, n) == "direct"], ["edge-canary"])

    def test_refused_on_a_private_host(self):
        reg = with_agent_tier("whole")
        self.assertEqual(reg["hosts"]["specpulse"]["exposure"], "private")
        for ip in AGENT_SOURCES:
            self.assertEqual(direct_answer(reg, "specpulse", ip), 403)
        # ... also when every public host is direct (the runbook's switch): a private host stays admin-only
        reg["edge_default"] = "direct"
        self.assertEqual(render.validate(reg), [])
        for ip in AGENT_SOURCES:
            self.assertEqual(direct_answer(reg, "specpulse", ip), 403)

    def test_refused_on_an_access_gated_host(self):
        reg = with_agent_tier("whole")
        for name in ("dsh", "proxmox", "openbao", "dw1", "qnap"):  # authelia and native, all Access-gated
            self.assertTrue(reg["hosts"][name]["access_gated"])
            for ip in AGENT_SOURCES:
                self.assertEqual(direct_answer(reg, name, ip), 403, (ip, name))

    def test_refused_on_a_publish_false_host(self):
        reg = zoned(with_agent_tier("whole"), publish=False)  # a staged host: a copy of router without its tiers
        self.assertEqual(render.validate(reg), [])
        self.assertEqual(direct_answer(reg, "ex-apex", "192.168.0.86"), "served")  # the LAN tier reaches it
        for ip in AGENT_SOURCES:
            self.assertEqual(direct_answer(reg, "ex-apex", ip), 403)

    def test_refused_on_a_restricted_path(self):
        reg = with_agent_tier("whole")
        self.assertTrue(reg["hosts"]["vault"]["restricted_paths"])
        for ip in AGENT_SOURCES:
            self.assertEqual(direct_answer(reg, "vault", ip, "/admin"), 403)
            self.assertEqual(direct_answer(reg, "vault", ip, "/api/sync"), 403)  # the host itself is LAN-only
        # with vault direct (served to every source) the path rule alone still refuses the agent tier
        reg["hosts"]["vault"]["edge"] = "direct"
        self.assertEqual(render.validate(reg), [])
        for ip in AGENT_SOURCES:
            self.assertEqual(direct_answer(reg, "vault", ip, "/api/sync"), "served")
            for path in ("/admin", "/admin/users", "/ADMIN", "//admin"):
                self.assertEqual(direct_answer(reg, "vault", ip, path), 403, path)
        self.assertEqual(direct_answer(reg, "vault", "192.168.0.86", "/admin"), "served")  # the admin tier

    def test_the_other_tiers_are_as_before(self):
        reg = with_agent_tier("whole")
        for name in sorted(reg["hosts"]):
            h, mode = reg["hosts"][name], render.effective_mode(reg, name)
            admin_only = mode == "private" or (mode == "tunnel" and h["access_gated"])
            self.assertEqual(direct_answer(reg, name, "192.168.0.86"), "served", name)           # the workstation
            self.assertEqual(direct_answer(reg, name, "192.168.0.8"), 403 if admin_only else "served", name)  # dw1
            self.assertEqual(direct_answer(reg, name, "10.244.0.220"),                             # a pod
                             "served" if h.get("cluster_access") or mode == "direct" else 403, name)
            self.assertEqual(direct_answer(reg, name, "203.0.113.7"), "served" if mode == "direct" else 403, name)

    def test_the_flag_is_refused_where_the_host_does_not_authenticate_every_request(self):
        self.assert_rejected(lambda r: r["hosts"]["proxmox"].update(agent_access=True),
                             "agent_access is refused on an access_gated host")
        self.assert_rejected(lambda r: r["hosts"]["dsh"].update(agent_access=True),
                             "agent_access is refused on an access_gated host")
        self.assert_rejected(lambda r: r["hosts"]["dsh"].update(agent_access=True, access_gated=False),
                             "agent_access needs auth native")
        self.assert_rejected(lambda r: r["hosts"]["status"].update(agent_access=True), "agent_access needs auth native")
        self.assert_rejected(lambda r: r["hosts"]["vault"].update(agent_access=True),
                             "agent_access is refused on an admin-tier host")
        self.assert_rejected(lambda r: r["hosts"]["specpulse"].update(agent_access=True),
                             "agent_access is refused on an admin-tier host")
        self.assert_rejected(lambda r: r["hosts"]["specpulse-ai"].update(agent_access=True, publish=False),
                             "agent_access is refused on a publish: false host")
        self.assert_rejected(lambda r: r["hosts"]["git"].update(lan_dns=False), "agent_access needs lan_dns: true")
        self.assert_rejected(lambda r: r["hosts"]["git"].update(agent_access="yes"), "agent_access: must be a bool")
        self.assert_rejected(lambda r: r.update(agent_sources=[]), "agent_access with an empty agent_sources")

    def test_agent_sources_are_single_addresses_outside_every_other_tier(self):
        self.assert_rejected(lambda r: r.pop("agent_sources"), "missing key 'agent_sources'")
        self.assert_rejected(lambda r: r.update(agent_sources="192.168.2.2/32"), "agent_sources: a list")
        self.assert_rejected(lambda r: r.update(agent_sources=["nope"]), "is not a CIDR")
        self.assert_rejected(lambda r: r["agent_sources"].append("192.168.2.0/24"), "is not a single IPv4 address")
        self.assert_rejected(lambda r: r["agent_sources"].append("fd00::2/128"), "is not a single IPv4 address")
        self.assert_rejected(lambda r: r["agent_sources"].append("192.168.2.2/32"), "listed twice")
        self.assert_rejected(lambda r: r["agent_sources"].append("10.244.1.1/32"), "overlaps cluster_sources")
        self.assert_rejected(lambda r: r.update(tunnel_trusted_proxies=["192.168.2.0/29"]),
                             "overlaps tunnel_trusted_proxies")
        # the exclusion and the tier are one change: an agent source still inside the LAN tier is refused ...
        self.assert_rejected(lambda r: r["agent_sources"].append("192.168.0.8/32"),
                             "agent_sources: 192.168.0.8/32 is inside the LAN tier")
        # ... also when the LAN tier gets the hosts' whole network one day: the exclusion of each host is what counts then
        def widened(reg):
            reg["trusted_sources"]["allow"].append("192.168.2.0/24")
            return reg
        self.assertEqual(render.validate(widened(with_agent_tier("whole", raw()))), [])
        self.assert_rejected(lambda r: widened(r)["trusted_sources"]["exclude"].remove("192.168.2.3/32"),
                             "agent_sources: 192.168.2.3/32 is inside the LAN tier")
        # ... and the admin tier cannot take one in either: what it includes has to be inside the LAN tier
        self.assert_rejected(lambda r: r["admin_sources"]["include"].append("192.168.2.2/32"),
                             "admin_sources.include: 192.168.2.2/32 is not inside the LAN tier")
        # ... and so no agent source is ever in the LAN or the admin tier
        import ipaddress
        lan, admin = render.source_tiers(committed())
        for ip in AGENT_SOURCES:
            self.assertFalse(any(ipaddress.ip_address(ip) in n for n in [*lan, *admin]), ip)

    def test_the_matchers_list_the_agent_addresses_after_the_lan(self):
        text = render.render(with_agent_tier("whole"))
        direct = text[text.index("https://:8443 {"):text.index("http://:8080 {")]
        tail = "".join(f" {ip}/32" for ip in AGENT_SOURCES)  # the registry's order
        line = lambda m: next(ln for ln in direct.splitlines() if ln.startswith(f"\t{m} not remote_ip "))  # noqa: E731
        lan = line("@not_lan").removeprefix("\t@not_lan not remote_ip ")
        self.assertEqual(line("@not_lan_or_agent"), f"\t@not_lan_or_agent not remote_ip {lan}{tail}")
        self.assertEqual(line("@not_lan_or_cluster_or_agent"),
                         f"\t@not_lan_or_cluster_or_agent not remote_ip {lan} 10.244.0.0/16{tail}")
        self.assertNotIn("192.168.0.2/3", lan)  # /31 or /32: what the registry excludes is out of the LAN tier
        self.assertNotIn("192.168.0.4/3", lan)
        self.assertNotIn("192.168.2.2/3", lan)
        self.assertNotIn("192.168.2.4/3", lan)

    def test_only_the_direct_listener_knows_the_agent_tier(self):
        reg = with_agent_tier("whole")
        text = render.render(reg)
        rest = text[text.index("http://:8080 {"):]  # the tunnel listener, the redirect, health and metrics
        self.assertNotIn("_or_agent", rest)
        # the HTTP redirect serves the LAN tier only, so an agent source gets its 403
        redirect = rest[rest.index("http://:8081 {"):]
        self.assertIn("respond @not_lan 403", redirect[:redirect.index("\n}\n")])
        # the flags and agent_sources do not touch the two: byte-identical in both states. (The exclusion does: the
        # redirect answers the three addresses 403, where it answered 308 while they were in the LAN tier.)
        base = with_agent_tier("closed")
        self.assertEqual(render.validate(base), [])
        plain = render.render(base)
        self.assertEqual(rest, plain[plain.index("http://:8080 {"):])
        self.assertNotIn("_or_agent", plain)  # no flagged host: no agent matcher is written at all
        for name in AGENT_HOSTS:
            self.assertEqual(render._host_body(reg, name, "tunnel", None), render._host_body(base, name, "tunnel", None))

    def test_the_flag_is_inert_on_a_direct_host(self):
        # edge_default: direct must still validate; a direct host has no source gate, so the flag adds nothing
        reg = with_agent_tier("whole", raw())
        reg["edge_default"] = "direct"
        self.assertEqual(render.validate(reg), [])
        for name in AGENT_HOSTS:
            self.assertFalse(any("_or_agent" in ln for ln in render._host_body(reg, name, "direct", None)), name)

    def test_the_agent_tier_is_never_a_maintenance_window_bypass(self):
        reg = with_agent_tier("whole")
        reg["hosts"]["specpulse-ai"]["agent_access"] = True  # a valid combination: native, published, not gated
        self.assertEqual(render.validate(reg), [])
        site = render.render_sites(reg)["site-specpulse-ai.caddy"]
        self.assertIn("\t@not_lan_or_cluster_or_agent not remote_ip ", site)
        window = site[site.index("\t@window_specpulse_ai {"):]
        window = window[:window.index("\n\t}\n")]
        self.assertIn("10.244.0.0/16", window)  # the cluster tier bypasses a window, as before
        for ip in AGENT_SOURCES:
            self.assertNotIn(f"{ip}/32", window)


class SmokeRoles(unittest.TestCase):
    """smoke.py --as: what each kind of source must get, and the curl script for a machine without the repository."""

    ADDR = {"trusted": "192.168.0.86", "automation": "192.168.0.8", "agent": "192.168.2.2", "untrusted": "203.0.113.7"}

    def test_expected_outcomes_follow_the_renderer(self):
        import smoke
        self.assertEqual(sorted(self.ADDR), sorted(smoke.ROLES))
        for state in ("whole", "closed"):
            reg = with_agent_tier(state)
            reg["hosts"]["vault"]["edge"] = "direct"
            for name in sorted(reg["hosts"]):
                for role, ip in self.ADDR.items():
                    got = smoke.expected(reg, name, role, {"status": 299})
                    want = {"status": 299} if direct_answer(reg, name, ip) == "served" else {"status": 403}
                    self.assertEqual(got, want, (state, name, role))

    def test_no_smoke_entry_asks_for_a_restricted_path(self):
        # expected() knows hosts, not paths, so each entry is asked here with its own path
        import smoke

        def wrong(reg):
            return [(name, path, role) for name, h in sorted(reg["hosts"].items())
                    for entry in (h["smoke"] if isinstance(h["smoke"], list) else [h["smoke"]])
                    for path in [entry.get("path", "/").split("?")[0]] for role, ip in self.ADDR.items()
                    if (smoke.expected(reg, name, role, entry) is entry) != (direct_answer(reg, name, ip, path) == "served")]
        reg = committed()
        self.assertEqual(wrong(reg), [])
        reg["hosts"]["vault"]["smoke"] = [{"status": 200}, {"path": "/admin", "status": 200}]
        self.assertEqual(wrong(reg), [("vault", "/admin", "automation")])

    def test_the_emitted_script_carries_every_check_and_no_surprise(self):
        import smoke
        reg = with_agent_tier("whole")
        text = smoke.emit_sh(reg, sorted(reg["hosts"]), "agent", reg["vip"])
        lines = text.splitlines()
        self.assertEqual(lines[0], "#!/bin/sh")
        checks = [ln for ln in lines if ln.startswith("chk ")]
        entries = sum(len(h["smoke"]) if isinstance(h["smoke"], list) else 1 for h in reg["hosts"].values())
        self.assertEqual(len(checks), entries + 1)  # and the unknown host
        for name in AGENT_HOSTS:
            self.assertIn(f"chk {name}.chifor.me / 200 ''", checks)
        self.assertIn("chk sso.chifor.me / 403 ''", checks)
        self.assertIn("chk proxmox.chifor.me / 403 ''", checks)
        self.assertIn("chk edge-smoke-unknown.chifor.me / 404 ''", checks)
        # a wildcard host is asked by its probe name, as main() asks it: curl refuses a URL with a `*`. It is an App host:
        # the Apps VIP admits the LAN tier alone, so an agent asks the VIP, whose direct listener serves no App (404).
        # The VIP's pair does not cover the App's name: the check's sixth field is the TLS name it does cover, the unknown
        # host's, after an empty fifth (the address: the VIP). The Host header stays the App's name (the TLS-backed test
        # below runs both modes against a certificate of that kind)
        self.assertIn("chk edge-smoke.c1.sandbox.chifor.me / 404 '' '' edge-smoke-unknown.chifor.me", checks)
        self.assertEqual([ln for ln in checks if "*" in ln], [])
        self.assertEqual([ln for ln in checks if ln.endswith(" edge-smoke-unknown.chifor.me")],
                         ["chk edge-smoke.c1.sandbox.chifor.me / 404 '' '' edge-smoke-unknown.chifor.me"])
        self.assertIn(f'--resolve "$sni:443:${{5:-{reg["vip"]}}}"', text)
        self.assertIn('-H "Host: $1"', text)
        self.assertIn('"https://$sni$2"', text)
        self.assertNotIn(reg["apps_vip"], text)  # no check of an agent goes to the Apps VIP
        # from the LAN tier the App host is asked on the Apps VIP, its address the check's fifth field
        for role in ("trusted", "automation"):
            lan = [ln for ln in smoke.emit_sh(reg, [SANDBOX], role, reg["vip"]).splitlines() if ln.startswith("chk ")]
            self.assertEqual(len(lan), 2)
            self.assertTrue(lan[0].startswith("chk edge-smoke.c1.sandbox.chifor.me / ") and
                            lan[0].endswith(f" {reg['apps_vip']}"), (role, lan[0]))
            self.assertEqual(lan[1], "chk edge-smoke-unknown.chifor.me / 404 ''")
        # the one curl call reads no curlrc (-q counts only as the first option) and uses no proxy
        (call,) = [ln[ln.index("curl "):] for ln in lines if "curl " in ln and not ln.startswith("#")]
        self.assertTrue(call.startswith("curl -q --noproxy '*' -sS "), call)
        self.assertEqual(lines[-1], 'exit "$fail"')
        for word in ("Authorization", "Cookie", "token", "password", "--user", " -k", "--insecure", "--data"):
            self.assertNotIn(word, text)
        # with the tier closed the same script asks for a refusal by the three hosts
        shut = smoke.emit_sh(with_agent_tier("closed"), list(AGENT_HOSTS), "agent", reg["vip"]).splitlines()
        self.assertEqual([ln for ln in shut if ln.startswith("chk ")][:-1],
                         [f"chk {name}.chifor.me / 403 ''" for name in AGENT_HOSTS])
        # as automation: the redirect's Location fragment travels quoted, and the admin surfaces are 403
        text = smoke.emit_sh(reg, ["home", "dsh"], "automation", reg["vip"])
        self.assertIn("chk home.chifor.me / 302 sso.chifor.me", text)
        self.assertIn("chk dsh.chifor.me / 403 ''", text)

    def test_emit_sh_opens_no_connection(self):
        import contextlib
        import io
        from unittest import mock
        import smoke
        out = io.StringIO()
        with mock.patch.object(smoke, "PinnedHTTPS", side_effect=AssertionError("connected")), \
                mock.patch.object(smoke.socket, "create_connection", side_effect=AssertionError("connected")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(smoke.main(["--as", "agent", "--emit-sh", "--host", "relay"]), 0)
        self.assertIn(f"chk relay.chifor.me / {200 if agent_tier_state(committed()) == 'whole' else 403} ''", out.getvalue())

    def test_the_vip_argument_is_an_ipv4_address(self):
        # it goes into the emitted script; the zone of an IPv6 address would be accepted by ip_address()
        import contextlib
        import io
        import smoke

        def emitted(vip):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    code = smoke.main(["--emit-sh", "--host", "relay", "--vip", vip])
                except SystemExit as e:
                    code = e.code
            return code, out.getvalue()
        for bad in ("$(id)", "192.168.0.51; id", '192.168.0.51" id "', "192.168.0.51\nid", "fe80::1%$(id)", "relay.chifor.me", ""):
            self.assertEqual(emitted(bad), (2, ""), bad)
        code, text = emitted("192.168.0.60")
        self.assertEqual(code, 0)
        self.assertIn('--resolve "$sni:443:${5:-192.168.0.60}"', text)
        self.assertNotIn("192.168.0.51", text)

    def test_off_the_lan_tier_an_app_host_is_asked_with_a_name_the_vip_certificate_covers(self):
        # TLS-backed, both modes. A server with a pair of the VIP's kind (*.chifor.me, which covers no App name) answers
        # 404 to every request, as the direct listener's catch-all does for an App's name. check() and the emitted script
        # verify the certificate, as they do against the live VIP. The App's check passes with the unknown host's name as
        # its TLS name and the App's as its Host. The same check by the App's own name, which is what they used to send,
        # fails on the certificate in both modes, so this test sees that regression.
        import http.server
        import os
        import shutil
        import ssl
        import subprocess
        import tempfile
        import threading
        from unittest import mock
        import smoke
        tools = {t: shutil.which(t) for t in ("openssl", "curl", "sh")}
        missing = [t for t, path in tools.items() if not path]
        if missing:  # a failure, not a skip
            self.fail(f"this test needs {', '.join(missing)} on PATH")
        reg = committed()
        app, unknown = render.probe_name(reg, SANDBOX), smoke.unknown_name(reg)
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "openssl.cnf").write_text(
            "[req]\ndistinguished_name = dn\n[dn]\n"
            "[ca]\nbasicConstraints = critical,CA:TRUE\nkeyUsage = critical,keyCertSign,cRLSign\n"
            "subjectKeyIdentifier = hash\n"
            f"[vip]\nbasicConstraints = critical,CA:FALSE\nkeyUsage = critical,digitalSignature\n"
            f"extendedKeyUsage = serverAuth\nsubjectAltName = DNS:*.{reg['zone']},DNS:{reg['zone']}\n"
            "subjectKeyIdentifier = hash\nauthorityKeyIdentifier = keyid\n", encoding="utf-8")
        key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
        # 30 days: check() fails a certificate that expires within 14
        for args in (["req", "-x509", "-config", "openssl.cnf", "-extensions", "ca", *key, "-days", "30",
                      "-subj", "/CN=edge smoke test CA", "-keyout", "ca.key", "-out", "ca.crt"],
                     ["req", "-new", "-config", "openssl.cnf", *key, "-subj", f"/CN={reg['zone']}",
                      "-keyout", "vip.key", "-out", "vip.csr"],
                     ["x509", "-req", "-in", "vip.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-set_serial", "2",
                      "-days", "30", "-extfile", "openssl.cnf", "-extensions", "vip", "-out", "vip.crt"]):
            subprocess.run([tools["openssl"], *args], cwd=tmp, check=True, capture_output=True)
        ca = str(tmp / "ca.crt")
        snis, hosts = [], []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hosts.append(self.headers["Host"])
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass  # a client that refuses the certificate (the control below) ends the handshake: no traceback

        server = Server(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(tmp / "vip.crt", tmp / "vip.key")
        context.sni_callback = lambda sock, name, ctx: snis.append(name)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        real = ssl.create_default_context
        trusting = functools.partial(real, cafile=ca)  # the VIP's pair verifies, as the system store verifies the live one

        # the Python check, for both roles outside the LAN tier
        for role in ("agent", "untrusted"):
            addr, want, sni = smoke.target(reg, SANDBOX, role, reg["vip"], reg["apps_vip"], reg["hosts"][SANDBOX]["smoke"])
            self.assertEqual((addr, want, sni), (reg["vip"], {"status": 404}, unknown), role)
            del snis[:], hosts[:]
            with mock.patch.object(smoke.ssl, "create_default_context", lambda *a, **k: trusting()):
                ok, detail = smoke.check("127.0.0.1", app, want, sni=sni, port=port)
                old_ok, old_detail = smoke.check("127.0.0.1", app, want, port=port)
            self.assertTrue(ok, (role, detail))
            self.assertIn(f"(TLS name {unknown})", detail)
            self.assertFalse(old_ok, role)
            self.assertIn("CERTIFICATE_VERIFY_FAILED", old_detail, role)
            self.assertEqual((snis, hosts), ([unknown, app], [app]), role)

        # the emitted script, on this server's port: the same TLS name and Host, and the same failure by the App's name.
        # The test's trust anchor reaches curl as --cacert AFTER the script's own options, so -q stays the first one: not
        # every curl build reads CURL_CA_BUNDLE, and Schannel also wants --ssl-no-revoke for a CA without a revocation list
        version = subprocess.run([tools["curl"], "-V"], capture_output=True, text=True).stdout
        schannel = "Schannel" in version and not any(b in version for b in ("OpenSSL", "GnuTLS", "wolfSSL", "mbedTLS"))
        (tmp / "bin").mkdir()
        (tmp / "bin" / "curl").write_bytes((
            f'#!/bin/sh\nexec "{tools["curl"].replace(chr(92), "/")}" "$@" --cacert "{ca.replace(chr(92), "/")}"'
            + (" --ssl-no-revoke" if schannel else "") + "\n").encode("utf-8"))
        (tmp / "bin" / "curl").chmod(0o755)
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        env.update(PATH=str(tmp / "bin") + os.pathsep + env["PATH"], HOME=str(tmp))
        for role in ("agent", "untrusted"):
            text = smoke.emit_sh(reg, [SANDBOX], role, "127.0.0.1")
            for old, new in ((":443:", f":{port}:"), ('"https://$sni$2"', f'"https://$sni:{port}$2"')):
                self.assertEqual(text.count(old), 1, (role, old))
                text = text.replace(old, new)
            line = f"chk {app} / 404 '' '' {unknown}"
            self.assertEqual(text.count(line + "\n"), 1, role)
            for script, rc, said in ((text, 0, "all passed"), (text.replace(line + "\n", f"chk {app} / 404 ''\n"), 1, "FAILED")):
                del snis[:], hosts[:]
                (tmp / "smoke.sh").write_bytes(script.encode("utf-8"))
                r = subprocess.run([tools["sh"], str(tmp / "smoke.sh")], capture_output=True, text=True, env=env, timeout=120)
                self.assertEqual((r.returncode, r.stdout.strip().splitlines()[-1]), (rc, said), (role, r.stdout, r.stderr))
                if rc == 0:
                    self.assertEqual((snis, hosts), ([unknown, unknown], [app, unknown]), role)
                else:
                    self.assertTrue(any(ln.startswith(f"FAIL {app}/") for ln in r.stdout.splitlines()), r.stdout)
                    self.assertEqual((snis, hosts), ([app, unknown], [unknown]), role)


def runtime_fixture():
    """scripts/tests/edge_runtime.py as a module: its checks and its case lists need no docker."""
    if str(ROOT / "scripts" / "tests") not in sys.path:
        sys.path.append(str(ROOT / "scripts" / "tests"))
    import edge_runtime
    return edge_runtime


def echoed(backend, headers):
    """A result of the fixture's client: the echo backend's 200, with the headers that reached it, in order."""
    return {"status": 200, "headers": {}, "body": json.dumps(
        {"method": "GET", "target": "/", "sni": None, "headers": [["X-Test-Backend", backend], *headers], "body": ""})}


class RuntimeChecks(unittest.TestCase):
    """What the runtime fixture accepts from the real Caddy, tried on made-up answers."""

    def test_expect_wants_each_forwarded_header_once(self):
        fx, backend, peer, forged = runtime_fixture(), "http://relay.svc:80", "198.18.0.98", "6.6.6.6"
        good = [["CF-Connecting-IP", peer], ["X-Real-IP", peer], ["X-Forwarded-For", peer], ["X-Forwarded-Proto", "https"],
                ["X-Forwarded-Host", "relay.chifor.me"]]

        def problems(headers):
            return fx.expect(echoed(backend, headers), 200, backend, peer, present={"X-Forwarded-Host": "relay.chifor.me"})
        self.assertEqual(problems(good), [])
        # a forged address before the right one, which a dictionary of the headers would hide: all three are reported
        doubled = [h for k, v in good[:3] for h in ([k, forged], [k, v])] + good[3:]
        got = problems(doubled)
        self.assertEqual(len(got), 3, got)
        for name, problem in zip(("cf-connecting-ip", "x-real-ip", "x-forwarded-for"), got):
            self.assertIn(name, problem)
            self.assertIn(forged, problem)
        for i, (name, value) in enumerate(good):  # and each header alone: forged first, forged last, repeated, absent
            for variant in ([[name, forged], [name, value]], [[name, value], [name, forged]], [[name, value]] * 2, []):
                got = problems(good[:i] + variant + good[i + 1:])
                self.assertEqual(len(got), 1, (name, variant, got))
                self.assertIn(name.lower(), got[0].lower())

    def test_every_agent_case_expects_what_the_rendered_listener_answers(self):
        # the fixture's cases follow the registry: with the tier closed they want the refusal, not the backend
        from unittest import mock
        fx, peer, refused = runtime_fixture(), "198.18.0.98", {"status": 403, "headers": {}, "body": ""}
        addresses = {n: "198.18.0.100" for n in ("trusted", "untrusted", "automation", "cluster", "tunnel", "excluded")}
        for state in ("whole", "closed"):
            reg = with_agent_tier(state)
            asked = set()
            with mock.patch.dict(fx.CLIENT_IP, dict(addresses, agent=peer)):
                direct, forced, flipped = fx.variant_direct(reg), fx.variant_forced(reg), fx.variant_flipped(reg)
                for variant, suite in ((reg, fx.suite_committed(reg)), (direct, fx.suite_direct(direct)),
                                       (forced, fx.suite_forced(forced)), (flipped, fx.suite_specpulse_pinned(flipped, "p"))):
                    names = {render.fqdn(variant, n): n for n in variant["hosts"]}
                    for source, case, check in suite:
                        if source != "agent" or case["port"] != 8443:
                            continue
                        name = names[case["host"]]
                        want = direct_answer(variant, name, AGENT_SOURCES[0], case["target"])
                        self.assertEqual(403 if check(refused) == [] else "served", want, (state, case["id"]))
                        if "url" in variant["hosts"][name]["backend"]:
                            reached = echoed(variant["hosts"][name]["backend"]["url"], [
                                ["CF-Connecting-IP", peer], ["X-Real-IP", peer], ["X-Forwarded-For", peer],
                                ["X-Forwarded-Proto", "https"], ["X-Forwarded-Host", case["host"]]])
                            self.assertEqual("served" if check(reached) == [] else 403, want, (state, case["id"]))
                        asked.add(name)
            self.assertLessEqual({*AGENT_HOSTS, "sso", "dsh", "specpulse", "vault"}, asked, state)


class EitherStateMayBeCommitted(unittest.TestCase):
    def test_the_tests_of_the_tier_hold_in_the_state_that_is_not_committed(self):
        # closing the tier is an emergency step: a correct registry must not be red here, whichever state it is in
        import shutil
        import tempfile
        from unittest import mock
        reg = with_agent_tier("closed" if agent_tier_state(committed()) == "whole" else "whole")
        with tempfile.TemporaryDirectory() as d:
            registry, out = pathlib.Path(d, "hostnames.yaml"), pathlib.Path(d, "proxy", "Caddyfile")
            registry.write_text(yaml.safe_dump(reg, sort_keys=False), encoding="utf-8")
            shutil.copytree(render.OUTPUT.parent, out.parent)
            for name, text in {out.name: render.render(reg), **render.render_sites(reg)}.items():
                (out.parent / name).write_text(text, encoding="utf-8")
            result = unittest.TestResult()
            with mock.patch.object(render, "REGISTRY", registry), mock.patch.object(render, "OUTPUT", out), \
                    mock.patch.object(render, "load", lambda *_: copy.deepcopy(reg)):
                loader = unittest.TestLoader()  # its own: the shared one carries the -k of the command line
                for case in (Rendering, AgentTier, SmokeRoles, RuntimeChecks):
                    loader.loadTestsFromTestCase(case).run(result)
        self.assertGreater(result.testsRun, 40)
        self.assertEqual([f"{t.id()}: {trace.strip().splitlines()[-1][:200]}" for t, trace in
                          [*result.failures, *result.errors]], [])


if __name__ == "__main__":
    unittest.main()
