#!/usr/bin/env python3
"""Runtime fixture for the edge proxy: the pinned Caddy, running configs rendered from the real
registry, asserted with real requests. Needs docker. Run from the repo root:

    python3 scripts/tests/edge_runtime.py

Unit tests (test_edge_render.py) check what the renderer writes; this checks what Caddy then DOES
with it, which is where header provenance and route ordering actually live.

Three source networks give the proxy three kinds of TCP peer (each run picks fresh /24s from the
benchmarking range 198.18.0.0/15, and every container and network carries this run's random id as a
label, so concurrent runs on one docker daemon never share or delete each other's resources):
  trusted    stands in for the LAN (the profile's allow range); .99 is the excluded address,
             standing in for the gateway's NAT-loopback source; .98 is excluded too and is the
             profile's agent tier, standing in for a Proxmox host's address, which a Relay agent VM
             arrives as (SNAT)
  untrusted  stands in for the internet
  tunnel     stands in for the cloudflared pods (the tunnel's trusted proxies)
HTTP backends become one echo server, HTTPS backends one TLS echo that also reports the SNI it got,
and Authelia a stand-in (allow / deny / anonymous) that reports the headers it received.

Three registry variants run: AS COMMITTED (every host tunnel-mode), DIRECT (edge_default direct, a
synthetic private host, vault's /admin made private) and FORCED (edge_default direct under
force_tunnel), so both modes, both global switches and the private rules are exercised whatever the
rollout phase. While specpulse.ai and auth.specpulse.ai are `publish: false`, a fourth, PUBLISHED, runs
them published (phase 4 ahead of its flip). Each registry zone's certificate pair is mounted where the DaemonSet
mounts it, and the certificate reloader runs beside Caddy as in the pod (it stages and activates the other zones'
sites), so SNI selection is real. The Workbricks Apps wildcard *.c1.sandbox.chifor.me gets its own suite (one label,
the admin tier only, both cookie removals and the Clear-Site-Data one, a policy on every answer, heads up to 1 MiB on
the apps listener :8444, the Apps VIP's :443, and only there, never the tunnel), and its pair the same reloader cases,
probed by one concrete name under it (render.probe_name). A request goes to the listener its name's LAN record points
at (listener_port): :8444 for a name under the apps domain, :8443 for every other. The reloader's own cases
(renewals, broken and missing pairs, a cold start without another zone's Secret, a Caddy restart on the staged copies)
and log redaction are tested last, after the failure cases that make Caddy write error logs.

NOT covered here, by construction: Kubernetes NetworkPolicy (docker networks do not apply it).
scripts/edge/netpol-check.sh exercises the tunnel listener's policy in the cluster.
"""
from __future__ import annotations

import copy
import functools
import importlib.util
import itertools
import json
import os
import pathlib
import random
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import render  # noqa: E402
import yaml  # noqa: E402  (render.py has already required PyYAML, with an install hint)
from test_edge_render import (HEX, SP_APP_HEALTH, SP_APP_ROUTES, SP_AUTH_ALLOWED, SP_AUTH_REFUSED,  # noqa: E402
                              SP_GUARDED)

DAEMONSET = ROOT / "kubernetes/apps/apps/edge/proxy/daemonset.yaml"
RELOADER = ROOT / "kubernetes/apps/apps/edge/proxy/cert-reloader.sh"
PROBE = ROOT / "kubernetes/apps/apps/edge/proxy/cert-probe.sh"
SUPPORT = pathlib.Path(__file__).resolve().parent / "edge_runtime"
# Pinned by digest, so a fixture failure is always attributable to the diff.
IMG_PY = "python:3.12-alpine@sha256:5789aa194f757888f41fa3d48e14b6feaa1b57c0af0b56fcb1372d6474d3bff0"
# The OpenSSL image (the DaemonSet's cert-probe) has no constant here: see probe_image().
LABEL = "ailab.edge-runtime"  # every resource: LABEL=<run id>, LABEL.started=<unix time>
STALE_AFTER = 2 * 3600       # a run older than this is dead (cancelled without cleanup): removed

# Filled in by Fixture.up(): the four /24 prefixes this run owns, and the addresses on them.
NETS: dict = {}
PROXY_IP: dict = {}
CLIENT_IP: dict = {}
PROFILE: dict = {}
CERT_SHA: dict = {}  # certificate name -> sha256 of the DER the fixture mounted for it (Fixture.mount_certs)
RUN = secrets.token_hex(4)
P = f"edgert-{RUN}"  # docker name prefix, unique per run
SENTINELS = ["SENTINEL-JWT-7f3a", "SENTINEL-KEY-91bc", "SENTINEL-AUTH-22de", "SENTINEL-Q-55aa",
             "SENTINEL-SECRET-3c1e"]
# sign-in data: a Referer (the previous URL, query included), a session cookie, a form POST body
SIGNIN_SENTINELS = ["SENTINEL-REF-0d7e", "SENTINEL-COOKIE-a915", "SENTINEL-BODY-c3f0"]
# what the echo puts in its `X-Test-Reply: oauth` answer's Location and Set-Cookie (edge_runtime/servers.py)
REPLY_SENTINELS = ["SENTINEL-LOC-4b1d", "SENTINEL-STATE-8e2f", "SENTINEL-SETCOOKIE-6a0c"]
# a share link's path segment (the nibe host's /share/<link>, at least 48 characters of the link alphabet)
SHARE_SENTINEL = "SENTINEL-SHARE-e5b7" + "x" * 40


@functools.cache
def probe_image() -> str:
    """The cert-probe container's image, READ from daemonset.yaml so the fixture runs cert-probe.sh
    under exactly what the pod runs. It used to be a copy here, asserted equal to the manifest, and
    Renovate moves only the manifest: every bump of the image failed CI until the copy was edited by
    hand (#1464, #1511). It must still be pinned by tag and digest, so a fixture failure is always
    attributable to the diff. Every caller calls this (cached: one read per run) rather than a
    module constant filled in later, so no reader can ever see an unset image."""
    images = []
    for doc in yaml.safe_load_all(DAEMONSET.read_text(encoding="utf-8")):
        if not isinstance(doc, dict) or doc.get("kind") != "DaemonSet":
            continue
        # Tolerant walk: a malformed manifest reaches the clean "found 0" exit below, not a traceback.
        pod = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
        images += [c.get("image") for c in pod.get("containers") or []
                   if isinstance(c, dict) and c.get("name") == "cert-probe"]
    if len(images) != 1:
        sys.exit(f"daemonset.yaml: expected one cert-probe container, found {len(images)}")
    # name (may carry a registry port) : tag (docker's tag grammar, so no '/' or ':') @ digest
    if not re.fullmatch(r"[^\s@]+:\w[\w.-]{0,127}@sha256:[0-9a-f]{64}", images[0] or ""):
        sys.exit(f"daemonset.yaml: the cert-probe image is not pinned by tag and digest: {images[0]!r}")
    return images[0]


def daemonset_env(container: str) -> dict:
    """The env of one edge-proxy container, as daemonset.yaml sets it: the fixture runs the sidecars with it."""
    for doc in yaml.safe_load_all(DAEMONSET.read_text(encoding="utf-8")):
        if isinstance(doc, dict) and doc.get("kind") == "DaemonSet":
            for c in doc["spec"]["template"]["spec"]["containers"]:
                if c["name"] == container:
                    return {e["name"]: e["value"] for e in c.get("env") or []}
    sys.exit(f"daemonset.yaml: no container {container}")


def probe_snis() -> list[str]:
    env = daemonset_env("cert-probe")
    return (env.get("PROBE_SNIS") or env.get("PROBE_SNI") or "edge-canary.chifor.me").split()


def cert_pairs() -> list[tuple[str, str]]:
    """(certificate, directory) per pair the reloader watches (daemonset.yaml CERT_PAIRS)."""
    raw = daemonset_env("cert-reloader").get("CERT_PAIRS") or "edge-wildcard=/certs"
    return [tuple(p.split("=", 1)) for p in raw.split()]


def caddy_image() -> str:
    m = re.search(r"image:\s*(caddy:[^\s]+)", DAEMONSET.read_text())
    if not m:
        sys.exit("no caddy image in daemonset.yaml")
    return m.group(1)


def _env():
    e = dict(os.environ)
    e["MSYS_NO_PATHCONV"] = "1"  # Git Bash on Windows would rewrite /container/paths
    return e


def docker(*args, check=True):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, env=_env())
    if check and r.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)}\n{r.stdout}\n{r.stderr}")
    return r


def user_args():
    """Run file-writing containers as the invoking user on POSIX hosts, so the host can read and
    clean what they write (the CI runner is an unprivileged user; docker would write root-owned
    files into the bind mounts)."""
    if hasattr(os, "getuid"):
        return ["--user", f"{os.getuid()}:{os.getgid()}"]
    return []


def labels():
    return ["--label", f"{LABEL}={RUN}", "--label", f"{LABEL}.started={int(time.time())}"]


def remove_stale_runs():
    """Containers and networks left by runs that died without cleanup (cancelled jobs), and only
    those: identified by this fixture's label and an age past STALE_AFTER."""
    now = int(time.time())
    for kind, ls, rm in (("container", ["ps", "-a"], ["rm", "-f"]), ("network", ["network", "ls"], ["network", "rm"])):
        r = docker(*ls, "--filter", f"label={LABEL}", "--format", "{{.ID}}", check=False)
        for oid in r.stdout.split():
            fmt = ("{{index .Config.Labels \"" + LABEL + ".started\"}}" if kind == "container"
                   else "{{index .Labels \"" + LABEL + ".started\"}}")
            started = docker("inspect", "--format", fmt, oid, check=False).stdout.strip()
            if started.isdigit() and now - int(started) > STALE_AFTER:
                docker(*rm, oid, check=False)


class Fixture:
    def __init__(self, work: pathlib.Path, reg: dict):
        self.work = work
        self.caddy = caddy_image()
        # one self-signed pair per registry zone, in work/<cert_dir>, mounted at cert_dir as daemonset.yaml does:
        # the default zone's wildcard, every other zone's own names
        self.zone_certs = {}
        self.zone_probes = {}  # certificate -> the concrete names a client sends for its zone (a wildcard's probe name)
        for zone, z in reg["zones"].items():
            in_zone = [n for n in sorted(reg["hosts"]) if render.zone_of(reg, n) == zone]
            names = [f"*.{zone}"] if zone == reg["zone"] else [render.fqdn(reg, n) for n in in_zone]
            self.zone_certs[z["certificate"]] = (z["cert_dir"].strip("/"), z["cert_dir"], names)
            self.zone_probes[z["certificate"]] = [render.probe_name(reg, n) for n in in_zone]

    def up(self):
        remove_stale_runs()
        for _ in range(20):
            k = random.randrange(256)
            prefixes = {"trusted": f"198.18.{k}", "untrusted": f"198.19.{k}",
                        "tunnel": f"198.18.{(k + 128) % 256}", "back": f"198.19.{(k + 128) % 256}",
                        "cluster": f"198.18.{(k + 64) % 256}"}
            created = []
            for name, prefix in prefixes.items():
                r = docker("network", "create", *labels(), "--subnet", f"{prefix}.0/24", f"{P}-{name}", check=False)
                if r.returncode != 0:
                    break
                created.append(name)
            if len(created) == len(prefixes):
                break
            for name in created:  # an overlap with another run: release ours and draw again
                docker("network", "rm", f"{P}-{name}", check=False)
        else:
            raise RuntimeError("no free 198.18.0.0/15 subnets for the fixture")
        NETS.update(prefixes)
        PROXY_IP.update({n: f"{prefixes[n]}.10" for n in ("trusted", "untrusted", "tunnel", "cluster")})
        # trusted = an admin-tier device; automation = inside the LAN but in the excluded statics block
        CLIENT_IP.update({"trusted": f"{prefixes['trusted']}.100", "automation": f"{prefixes['trusted']}.20",
                          "excluded": f"{prefixes['trusted']}.99", "agent": f"{prefixes['trusted']}.98",
                          "untrusted": f"{prefixes['untrusted']}.20", "tunnel": f"{prefixes['tunnel']}.20",
                          "cluster": f"{prefixes['cluster']}.20"})
        PROFILE.update({"echo": "http://echo:8080", "echo_tls": "https://echotls:8443", "authelia": "auth:9091",
                        "allow": [f"{prefixes['trusted']}.0/24"],
                        "exclude": [f"{prefixes['trusted']}.99/32", f"{prefixes['trusted']}.98/32"],
                        "agent": [f"{prefixes['trusted']}.98/32"],
                        "admin_exclude": [f"{prefixes['trusted']}.0/27"], "admin_include": [],
                        "tunnel_trusted": [f"{prefixes['tunnel']}.0/24"],
                        "cluster": [f"{prefixes['cluster']}.0/24"]})
        for d in ("config", "openbao-ca", "echocerts"):
            (self.work / d).mkdir()
        (self.work / "openbao-ca" / "ca.crt").write_text("")
        for cert, (subdir, _mount, names) in self.zone_certs.items():
            self.make_cert(subdir, names[0], sans=names[1:])
            CERT_SHA[cert] = self.fingerprint(subdir)
        self.make_cert("echocerts", "echotls", names=("echo.crt", "echo.key"))
        for kind, alias, extra in (("echo", "echo", []), ("auth", "auth", []),
                                   ("echo-tls", "echotls", ["-v", f"{self.work / 'echocerts'}:/certs:ro"])):
            docker("run", "-d", *labels(), "--name", f"{P}-{kind}", "--network", f"{P}-back",
                   "--network-alias", alias, "-v", f"{SUPPORT}:/t:ro", *extra, IMG_PY,
                   "python", "/t/servers.py", kind)

    def make_cert(self, subdir, cn, key_from=None, names=("tls.crt", "tls.key"), sans=()):
        """A self-signed pair in work/<subdir> for cn (and sans). key_from pairs a NEW certificate with
        another directory's key: a mismatched pair."""
        d = self.work / subdir
        d.mkdir(exist_ok=True)
        crt, key = names
        keyout = "unused.key" if key_from else key
        san = ",".join(f"DNS:{n}" for n in (cn, *sans))
        docker("run", "--rm", *user_args(), "-v", f"{d}:/o", probe_image(), "req", "-x509", "-newkey", "rsa:2048",
               "-nodes", "-days", "2", "-subj", f"/CN={cn}", "-addext", f"subjectAltName={san}",
               "-keyout", f"/o/{keyout}", "-out", f"/o/{crt}")
        if key_from:
            shutil.copy(self.work / key_from / "tls.key", d / key)

    def fingerprint(self, subdir):
        import hashlib
        import ssl
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert((self.work / subdir / "tls.crt").read_text())).hexdigest()

    def start_proxy(self, reg: dict, reloader: bool = True, faults: bool = False):
        """A fresh proxy (a new pod: its staged copies start empty) on the config rendered from `reg`: the Caddyfile
        and the site files in /etc/caddy, as the ConfigMap mounts them. With `reloader`, cert-reloader.sh runs beside
        Caddy as in the pod, and this returns once it has loaded the base pair and staged and activated every other
        zone whose pair is mounted."""
        docker("rm", "-f", f"{P}-proxy", check=False)
        etc, staged = self.work / "etc", self.work / "staged"
        for d in (etc, staged):
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir()
        def config(text):
            if not faults:
                return text
            return text.replace("reverse_proxy http://echo:8080 {",
                                "error /fixture-503 503\nerror /fixture-504 504\nreverse_proxy http://127.0.0.1:1 {")

        (etc / "Caddyfile").write_text(config(render.render(reg, PROFILE)), encoding="utf-8", newline="\n")
        self.sites = render.render_sites(reg, PROFILE)
        for name, text in self.sites.items():
            (etc / name).write_text(config(text), encoding="utf-8", newline="\n")
        docker("create", *labels(), *user_args(), "--name", f"{P}-proxy", "--network", f"{P}-trusted",
               "--ip", PROXY_IP["trusted"], "--network-alias", "edgeproxy",
               "-e", "XDG_DATA_HOME=/config/data", "-e", "XDG_CONFIG_HOME=/config",
               "--tmpfs", "/etc/edge-maintenance:mode=1777",
               "-v", f"{etc}:/etc/caddy:ro", "-v", f"{staged}:{render.STAGED_DIR}",
               *[a for subdir, mount, _ in self.zone_certs.values() for a in ("-v", f"{self.work / subdir}:{mount}:ro")],
               "-v", f"{self.work / 'config'}:/config",
               "-v", f"{self.work / 'openbao-ca'}:/openbao-ca:ro",
               "-v", f"{RELOADER}:/reloader.sh:ro",
               self.caddy)
        for net in ("untrusted", "tunnel", "cluster", "back"):
            args = ["network", "connect", "--alias", "edgeproxy"]
            if net in PROXY_IP:
                args += ["--ip", PROXY_IP[net]]
            docker(*args, f"{P}-{net}", f"{P}-proxy")
        (self.work / "config" / "reloader" / "metrics").unlink(missing_ok=True)
        docker("start", f"{P}-proxy")
        self.wait_up()
        if reloader:
            self.start_reloader()
            if not wait_for(self.reloader_settled, 30):
                raise RuntimeError("the reloader did not settle:\n" + reloader_metrics(self))

    def wait_up(self):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            r = self.request("trusted", [{"id": "up", "port": 8082, "host": "x", "target": "/healthz"}])
            if r and r[0].get("status") == 200:
                return
            time.sleep(0.5)
        raise RuntimeError("proxy did not come up:\n" + docker("logs", f"{P}-proxy", check=False).stderr[-3000:])

    def start_reloader(self):
        """cert-reloader.sh with the DaemonSet's env (one pass a second), in the proxy's container: the same files,
        the same uid, the same admin API on localhost, as the sidecar has in the pod. Returns once it has said its first
        line: `docker exec -d` reports neither a script that did not start nor a log that could not be opened."""
        env = daemonset_env("cert-reloader")
        args = [a for k in ("CERT_PAIRS", "BASE_CERTIFICATE", "STAGED_DIR") for a in ("-e", f"{k}={env[k]}")]
        before = self.reloader_said("watching ")
        docker("exec", "-d", "-e", "RELOAD_INTERVAL=1", *args, f"{P}-proxy",
               "sh", "-c", "exec sh /reloader.sh >>/config/reloader.log 2>&1")
        if not wait_for(lambda: self.reloader_said("watching ") > before):
            raise RuntimeError("the reloader did not start, or could not write /config/reloader.log")

    def reloader_lines(self):
        p = self.work / "config" / "reloader.log"
        return p.read_text(encoding="utf-8", errors="replace").splitlines() if p.exists() else []

    def reloader_said(self, start):
        """How many lines of the reloaders of this run begin with this."""
        return sum(line.startswith(f"cert-reloader: {start}") for line in self.reloader_lines())

    def reloader_log(self):
        """What the reloaders of this run said, in order; a line repeated pass after pass stands once, with its count.
        The last 200 of these."""
        said = [f"{len(list(same)):4d}x {line}" for line, same in itertools.groupby(self.reloader_lines())]
        return "\n".join(said[-200:])

    def mounted(self, cert):
        d = self.work / self.zone_certs[cert][0]
        return (d / "tls.crt").exists() and (d / "tls.key").exists()

    def active(self, cert):
        return (self.work / "staged" / "sites" / f"{cert}.caddy").exists()

    def reloader_settled(self):
        """Every mounted pair loaded, and the site of every other zone whose pair is mounted active."""
        m = reloader_metrics(self)
        for cert, _ in cert_pairs():
            if self.mounted(cert) and f'edge_cert_files_not_loaded{{certificate="{cert}"}} 0' not in m:
                return False
            if f"site-{cert}.caddy" in self.sites and self.mounted(cert) and not self.active(cert):
                return False
        return "edge_cert_reloads_total 0" not in m

    def request(self, source, cases):
        net = "trusted" if source in ("excluded", "automation", "agent") else source
        f = self.work / f"cases-{source}.json"
        f.write_text(json.dumps(cases))
        r = docker("run", "--rm", *labels(), "--network", f"{P}-{net}", "--ip", CLIENT_IP[source],
                   "-v", f"{SUPPORT}:/t:ro", "-v", f"{f}:/cases.json:ro", IMG_PY,
                   "python", "/t/client.py", "/cases.json", PROXY_IP[net], check=False)
        return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]

    def logs(self):
        r = docker("logs", f"{P}-proxy", check=False)
        return r.stdout + r.stderr

    def down(self):
        r = docker("ps", "-aq", "--filter", f"label={LABEL}={RUN}", check=False)
        for cid in r.stdout.split():
            docker("rm", "-f", cid, check=False)
        r = docker("network", "ls", "-q", "--filter", f"label={LABEL}={RUN}", check=False)
        for nid in r.stdout.split():
            docker("network", "rm", nid, check=False)


# --------------------------------------------------------------------------------------------
# cases. Each: (source, request, check). Checks return a list of problems (empty = pass).


# The listeners a LAN client reaches through the VIPs: the direct one (the VIP's :443) and the apps one (the Apps VIP's
# :443, ADR 0040, amendment 2026-12-26). The fixture connects to the proxy's ports, so the port stands in for the VIP.
DIRECT_PORT, APPS_PORT = 8443, 8444


def listener_port(name):
    """The listener a name's LAN record leads to: APPS_PORT for a name at or under the apps domain, DIRECT_PORT for
    every other."""
    name = name.lower().rstrip(".")
    return APPS_PORT if any(name == d or name.endswith("." + d) for d in render.COOKIELESS_DOMAINS) else DIRECT_PORT


def direct(id_, host, target="/", sni=None, headers=(), port=None):
    """A TLS request to the listener the SNI's name leads to (listener_port), or to `port`."""
    return {"id": id_, "port": port or listener_port(sni or host), "tls": True, "sni": sni or host, "host": host,
            "target": target, "headers": list(headers)}


def tunnel(id_, host, target="/", cf_ip="203.0.113.7", visitor='{"scheme":"https"}', headers=()):
    h = []
    if cf_ip is not None:
        h.append(["CF-Connecting-IP", cf_ip])
    if visitor is not None:
        h.append(["Cf-Visitor", visitor])
    return {"id": id_, "port": 8080, "host": host, "target": target, "headers": h + list(headers)}


SPOOF = [["X-Forwarded-For", "6.6.6.6"], ["X-Real-IP", "6.6.6.6"], ["True-Client-IP", "6.6.6.6"],
         ["Forwarded", "for=6.6.6.6"], ["Remote-User", "mallory"], ["Remote-Groups", "admins"],
         ["X-Forwarded-Host", "evil.example"], ["X-Forwarded-Proto", "http"], ["Cdn-Loop", "x"]]
CF_SPOOF = [["CF-Connecting-IP", "6.6.6.6"], ["Cf-Ray", "spoofed"], ["Cf-Access-Jwt-Assertion", "forged"]]


def echo(res):
    try:
        return json.loads(res["body"])
    except (ValueError, KeyError, TypeError):
        return None


def echo_headers(res):
    """name -> the LAST value the backend got: enough to read one, never to show that there was only one."""
    e = echo(res)
    return {k.lower(): v for k, v in e["headers"]} if e else None


def raw_headers(res):
    """name -> every value the backend got, in order (the echo keeps duplicates)."""
    got = {}
    for k, v in (echo(res) or {}).get("headers", []):
        got.setdefault(k.lower(), []).append(v)
    return got


SIGNIN_FORM = f"state=st-{SIGNIN_SENTINELS[2]}&code=cd-{SIGNIN_SENTINELS[2]}&iss=https%3A%2F%2Fauth.example%2Frealms%2Fx"
SIGNIN_HEADERS = [["Content-Type", "application/x-www-form-urlencoded"],
                  ["Referer", f"https://auth.example/realms/x/login-actions/authenticate?session_code={SIGNIN_SENTINELS[0]}"],
                  ["Cookie", f"sp_csrf={SIGNIN_SENTINELS[1]}; sp_flow=f1"], ["Origin", "https://auth.example"],
                  ["X-Test-Reply", "oauth"]]


def signin_post(id_, host, target="/auth/callback", listener="direct"):
    """A form POST callback (state, code, iss) with its cookies and Referer, answered by a 303 with a Location and a
    Set-Cookie: the shape of an OIDC callback."""
    case = direct(id_, host, target, headers=SIGNIN_HEADERS) if listener == "direct" else \
        tunnel(id_, host, target, headers=SIGNIN_HEADERS)
    return dict(case, method="POST", body=SIGNIN_FORM)


def signin_kept(res, backend=None, host=None, client=None):
    """The callback reached the backend unchanged (method, target, body, cookie, Origin, Referer, Host) and its 303,
    Location and Set-Cookie reached the client unchanged."""
    errs = expect(res, 303, backend, client, present={"Host": host} if host else None)
    if errs:
        return errs
    e, eh = echo(res), echo_headers(res)
    if e["method"] != "POST" or e["body"] != SIGNIN_FORM:
        errs.append(f"the form changed: {e['method']} {e['body']!r}")
    for k, v in SIGNIN_HEADERS:
        if eh.get(k.lower()) != v:
            errs.append(f"{k} changed: {eh.get(k.lower())!r}")
    if not any(REPLY_SENTINELS[0] in v and REPLY_SENTINELS[1] in v for v in res["headers"].get("location", [])):
        errs.append(f"Location changed: {res['headers'].get('location')}")
    if not any(REPLY_SENTINELS[2] in v for v in res["headers"].get("set-cookie", [])):
        errs.append(f"Set-Cookie changed: {res['headers'].get('set-cookie')}")
    errs += cache_policy(res, host)
    return errs


NO_STORE_HOSTS = set()  # the names of the hosts with backend no_store in the registry; main() fills it
NO_TRANSFORM_HOSTS = set()  # of these, the ones with keep_no_transform; main() fills it too


def cache_policy(res, host, upstream=None):
    """The Cache-Control the client got: exactly `no-store` on a sign-in host (backend no_store), whatever the
    upstream sent, and `no-store, no-transform` where that held no-transform on a host that keeps it
    (keep_no_transform); elsewhere the upstream's own, unchanged, or none. Never an Age (nothing in between stored it)."""
    got = res["headers"].get("cache-control", [])
    want = ["no-store"] if host in NO_STORE_HOSTS else ([upstream] if upstream else [])
    if host in NO_TRANSFORM_HOSTS and "no-transform" in (upstream or "").lower():
        want = ["no-store, no-transform"]
    errs = [] if got == want else [f"Cache-Control {got} != {want}"]
    if res["headers"].get("age"):
        errs.append(f"an Age header: {res['headers']['age']}")
    return errs


def seq(res):
    return (res.get("headers") or {}).get("x-test-seq", [None])[0]


def cached(res, host, upstream=None, status=200, backend=None):
    """A plain answer: its status (and backend), and the Cache-Control cache_policy() wants."""
    return expect(res, status, backend) + cache_policy(res, host, upstream)


def one_forwarded_port(res):
    """The backend saw exactly one X-Forwarded-Port, 443, whatever the client sent (the echo lists duplicates)."""
    e = echo(res)
    got = [v for k, v in (e or {}).get("headers", []) if k.lower() == "x-forwarded-port"]
    return [] if got == ["443"] else [f"X-Forwarded-Port reached the backend as {got}"]


def forwarded_once(res, host, client):
    """The raw header list the backend got: exactly one client address in each of CF-Connecting-IP, X-Real-IP and
    X-Forwarded-For, the client's, and exactly one X-Forwarded-Host (the host, whatever its case or trailing dot),
    X-Forwarded-Proto `https` and X-Forwarded-Port `443`, whatever the client sent."""
    if echo(res) is None:
        return ["not an echo response"]
    got = raw_headers(res)
    want = {"cf-connecting-ip": lambda v: v == client, "x-real-ip": lambda v: v == client,
            "x-forwarded-for": lambda v: v == client, "x-forwarded-host": lambda v: v.lower().rstrip(".") == host,
            "x-forwarded-proto": lambda v: v == "https", "x-forwarded-port": lambda v: v == "443"}
    return [f"{name} reached the backend as {got.get(name, [])}" for name, ok in want.items()
            if len(got.get(name, [])) != 1 or not ok(got[name][0])]


def host_variants(host):
    """The same name as a client can spell it: upper case, a trailing dot, both."""
    return [host.upper(), host + ".", host.upper() + "."]


def refused_or(routed):
    """A host variant is either refused before any backend (a 4xx from the proxy), or routed exactly as the canonical
    name is (the `routed` check)."""
    return lambda r: [] if (not r.get("error") and 400 <= r["status"] < 500 and echo(r) is None) else routed(r)


def same_host(res, host):
    eh = echo_headers(res) or {}
    return [] if eh.get("host", "").lower().rstrip(".") == host else [f"Host reached the backend as {eh.get('host')!r}"]


def distinct_answers(results, ids):
    """Each request reached the backend: every answer has its own X-Test-Seq (none was replayed or stored)."""
    seqs = [seq(results.get(i, {})) for i in ids]
    return [] if None not in seqs and len(set(seqs)) == len(seqs) else [f"X-Test-Seq {seqs}: not one per request"]


def expect(res, status, backend=None, client=None, absent=(), present=None, location=None, sni=None):
    """The answer has `status` (and `location`), and what reached the backend is as named. `client`: exactly one value
    in each of CF-Connecting-IP, X-Real-IP and X-Forwarded-For, that address, and one X-Forwarded-Proto, https.
    `present`: exactly one value of each header, that one. Both read the raw list, so a forged value beside the right
    one is a fault, whichever comes first."""
    errs = []
    if res.get("error"):
        return [f"transport error {res['error']}"]
    if res["status"] != status:
        return [f"status {res['status']} != {status} (body {res['body'][:120]!r})"]
    if location and not any(location in v for v in res["headers"].get("location", [])):
        errs.append(f"location {res['headers'].get('location')} lacks {location!r}")
    if backend or client or absent or present or sni:
        eh, raw = echo_headers(res), raw_headers(res)
        if eh is None:
            return errs + ["not an echo response"]
        if backend and eh.get("x-test-backend") != backend:
            errs.append(f"backend {eh.get('x-test-backend')} != {backend}")
        once = {**({"cf-connecting-ip": client, "x-real-ip": client, "x-forwarded-for": client,
                    "x-forwarded-proto": "https"} if client else {}), **(present or {})}
        for h, v in once.items():
            if raw.get(h.lower()) != [v]:
                errs.append(f"{h} reached the backend as {raw.get(h.lower(), [])}, not once as {v!r}")
        for h in absent:
            if h.lower() in eh:
                errs.append(f"{h} reached the backend: {eh[h.lower()]!r}")
        if sni and echo(res).get("sni") != sni:
            errs.append(f"SNI {echo(res).get('sni')!r} != {sni!r}")
    return errs


def not_backend(res, status):
    """The request was answered by the proxy or the auth service and never reached a backend."""
    if res.get("error"):
        return [f"transport error {res['error']}"]
    errs = [] if res["status"] == status else [f"status {res['status']} != {status}"]
    if echo(res) is not None:
        errs.append("the backend was reached")
    return errs


# what an answer needs for its connection; any other header is a word of the host, or of what answered
CONNECTION_HEADERS = {"alt-svc", "connection", "content-length", "date", "keep-alive", "transfer-encoding"}


def bare_403(res):
    """The edge's own refusal and nothing else: a 403 with an empty body and no header but the connection's."""
    if res.get("error"):
        return [f"transport error {res['error']}"]
    errs = not_backend(res, 403)
    if res["body"]:
        errs.append(f"a body: {res['body'][:60]!r}")
    if extra := sorted(set(res["headers"]) - CONNECTION_HEADERS):
        errs.append(f"headers {extra} on the 403")
    return errs


def refused_to_agents(reg, closed=lambda r: []):
    """The check of an agent-tier request to a host that does not admit the tier: the bare 403, on every host alike.
    With the tier closed (no agent source) the address is one more that nobody lists, and its 403 carries the host's own
    headers like everybody's, which `closed` checks."""
    return bare_403 if reg["agent_sources"] else lambda r: not_backend(r, 403) + closed(r)


def served(res, certificate):
    """The TLS handshake presented the fixture's pair for `certificate` (SNI selection)."""
    if res.get("error"):
        return [f"transport error {res['error']}"]
    want = CERT_SHA[certificate]
    if res.get("peer_sha256") != want:
        got = [c for c, s in CERT_SHA.items() if s == res.get("peer_sha256")] or [res.get("peer_sha256")]
        return [f"served {got[0]}, not {certificate}"]
    return []


def target_kept(res, target):
    """The backend received the request target byte for byte (path and query)."""
    e = echo(res)
    return [] if e and e["target"] == target else [f"target {e and e['target']!r} != {target!r}"]


SP, SPA = "specpulse.ai", "auth.specpulse.ai"
NIBE = "nibe.chifor.me"
DISCOVERY = "/realms/sp-login/.well-known/openid-configuration"


def suite_specpulse(reg):
    """specpulse.ai and auth.specpulse.ai as the registry has them (unpublished in phase 3, published through the
    tunnel from phase 4): never the WAN on the direct listener, their own certificate by SNI, the app's health
    endpoint refused, Keycloak's anchored allowlist."""
    app, idp = reg["hosts"]["specpulse-ai"]["backend"]["url"], reg["hosts"]["specpulse-ai-auth"]["backend"]["url"]
    T, C = CLIENT_IP["trusted"], CLIENT_IP["cluster"]
    fwd = lambda host: {"Host": host, "X-Forwarded-Host": host, "X-Forwarded-Port": "443"}  # noqa: E731
    stripped = ["Cf-Ray", "Cf-Access-Jwt-Assertion", "Forwarded", "True-Client-IP", "Remote-User", "Cdn-Loop"]
    cases = [
        # SNI selection: each zone's own pair; the wildcard for every other name and without SNI
        ("trusted", direct("sni-sp", SP), lambda r: served(r, "specpulse-ai")),
        ("trusted", direct("sni-spa", SPA, DISCOVERY), lambda r: served(r, "specpulse-ai")),
        ("trusted", direct("sni-router", "router.chifor.me"), lambda r: served(r, "edge-wildcard")),
        ("trusted", dict(direct("sni-none", "router.chifor.me"), sni=""), lambda r: served(r, "edge-wildcard")),
        ("trusted", direct("sni-other", SP, sni="nope.example"), lambda r: served(r, "edge-wildcard")),
        # routing and trust follow Host, whatever the SNI
        ("trusted", direct("sni-sp-host-router", "router.chifor.me", sni=SP),
         lambda r: expect(r, 200, reg["hosts"]["router"]["backend"]["url"]) + served(r, "specpulse-ai")),
        ("untrusted", direct("sni-router-host-sp", SP, sni="router.chifor.me"), lambda r: not_backend(r, 403)),
        # source tiers: the LAN (automation included) and the cluster tier; never the WAN or the gateway's NAT
        ("trusted", direct("sp-lan", SP, headers=SPOOF + CF_SPOOF),
         lambda r: expect(r, 200, app, T, absent=stripped, present=fwd(SP))),
        ("trusted", direct("spa-lan", SPA, DISCOVERY, headers=SPOOF + CF_SPOOF),
         lambda r: expect(r, 200, idp, T, absent=stripped, present=fwd(SPA))),
        ("automation", direct("sp-automation", SP), lambda r: expect(r, 200, app, CLIENT_IP["automation"])),
        ("cluster", direct("sp-cluster", SP), lambda r: expect(r, 200, app, C, present=fwd(SP))),
        ("cluster", direct("spa-cluster", SPA, "/realms/sp-login/protocol/openid-connect/certs"),
         lambda r: expect(r, 200, idp, C, present=fwd(SPA))),
        ("untrusted", direct("sp-wan", SP, headers=SPOOF), lambda r: not_backend(r, 403)),
        ("untrusted", direct("spa-wan", SPA, DISCOVERY, headers=SPOOF), lambda r: not_backend(r, 403)),
        ("excluded", direct("sp-gw", SP), lambda r: not_backend(r, 403)),
        ("excluded", direct("spa-gw", SPA, DISCOVERY), lambda r: not_backend(r, 403)),
        # the app: query, form POST callback (cookies, Referer, Origin, the 303 and its Set-Cookie) unchanged
        ("trusted", direct("sp-query", SP, "/auth/ready?state=s1&code=c1&iss=https%3A%2F%2Fauth.specpulse.ai"),
         lambda r: expect(r, 200, app) + target_kept(r, "/auth/ready?state=s1&code=c1&iss=https%3A%2F%2Fauth.specpulse.ai")),
        ("trusted", signin_post("sp-callback", SP), lambda r: signin_kept(r, app, SP, T)),
        ("cluster", signin_post("sp-callback-cluster", SP, "/api/v1/commands/logout"), lambda r: signin_kept(r, app, SP, C)),
        ("trusted", signin_post("spa-token", SPA, "/realms/sp-login/protocol/openid-connect/token"),
         lambda r: signin_kept(r, idp, SPA, T)),
        ("trusted", direct("spa-auth-query", SPA, "/realms/sp-login/protocol/openid-connect/auth?client_id=sp&"
                           "redirect_uri=https%3A%2F%2Fspecpulse.ai%2Fauth%2Fcallback&response_mode=form_post&state=s"),
         lambda r: expect(r, 200, idp) + target_kept(r, "/realms/sp-login/protocol/openid-connect/auth?client_id=sp&"
                                                    "redirect_uri=https%3A%2F%2Fspecpulse.ai%2Fauth%2Fcallback&response_mode=form_post&state=s")),
        # the cache policy: exactly no-store on both sign-in hosts, the edge's own refusals included, whatever the
        # upstream sent (none, its own no-store, a static asset's `public, max-age=3600`, which the edge replaces);
        # other hosts keep the upstream's own unchanged
        ("trusted", direct("sp-cache-default", SP, "/app"), lambda r: cached(r, SP, backend=app)),
        ("trusted", direct("sp-cache-nostore", SP, "/app", headers=[["X-Test-Reply", "no-store"]]),
         lambda r: cached(r, SP, "no-store", backend=app)),
        # the app's no-transform is kept beside no-store, whatever else its value holds; the sign-in host's is not
        ("trusted", direct("sp-cache-notransform", SP, "/app", headers=[["X-Test-Reply", "no-transform"]]),
         lambda r: cached(r, SP, "no-store, no-transform", backend=app)),
        ("trusted", direct("sp-cache-asset", SP, "/static/x.css", headers=[["X-Test-Reply", "cacheable"]]),
         lambda r: cached(r, SP, "public, max-age=3600", backend=app)),
        ("trusted", direct("sp-cache-asset-notransform", SP, "/static/x.css",
                           headers=[["X-Test-Reply", "cacheable-no-transform"]]),
         lambda r: cached(r, SP, "No-Transform, public, max-age=3600", backend=app)),
        ("trusted", direct("spa-cache-notransform", SPA, "/resources/x/login/sp/css/login.css",
                           headers=[["X-Test-Reply", "cacheable-no-transform"]]),
         lambda r: cached(r, SPA, "No-Transform, public, max-age=3600", backend=idp)),
        ("trusted", direct("spa-cache-default", SPA, DISCOVERY), lambda r: cached(r, SPA, backend=idp)),
        ("trusted", direct("spa-cache-nostore", SPA, "/realms/sp-login/protocol/openid-connect/token",
                           headers=[["X-Test-Reply", "no-store"]]), lambda r: cached(r, SPA, "no-store", backend=idp)),
        ("trusted", direct("spa-cache-asset", SPA, "/resources/x/login/sp/css/login.css",
                           headers=[["X-Test-Reply", "cacheable"]]),
         lambda r: cached(r, SPA, "public, max-age=3600", backend=idp)),
        ("trusted", direct("sp-cache-edge404", SP, "/healthz"), lambda r: not_backend(r, 404) + cache_policy(r, SP)),
        ("trusted", direct("spa-cache-edge404", SPA, "/admin/"), lambda r: not_backend(r, 404) + cache_policy(r, SPA)),
        ("untrusted", direct("sp-cache-edge403", SP), lambda r: not_backend(r, 403) + cache_policy(r, SP)),
        # ... but for the agent tier, whose refusal is the same bare 403 on every host (a 403 is stored only where a
        # header allows it)
        ("agent", direct("sp-cache-agent403", SP), refused_to_agents(reg, lambda r: cache_policy(r, SP))),
        ("agent", direct("spa-cache-agent403", SPA, DISCOVERY), refused_to_agents(reg, lambda r: cache_policy(r, SPA))),
        ("trusted", direct("router-cache-none", "router.chifor.me"),
         lambda r: cached(r, "router.chifor.me", backend=reg["hosts"]["router"]["backend"]["url"])),
        ("trusted", direct("router-cache-upstream", "router.chifor.me", headers=[["X-Test-Reply", "cacheable"]]),
         lambda r: cached(r, "router.chifor.me", "public, max-age=3600")),
        # X-Forwarded-Port: conflicting client values never reach the backend, only the edge's one 443
        ("trusted", direct("sp-xfp", SP, headers=[["X-Forwarded-Port", "8443"], ["X-Forwarded-Port", "80"],
                                                  ["X-Forwarded-Port", "443, 1"]]),
         lambda r: expect(r, 200, app) + one_forwarded_port(r)),
        ("cluster", direct("spa-xfp", SPA, DISCOVERY, headers=[["X-Forwarded-Port", "1"], ["x-forwarded-port", "443"]]),
         lambda r: expect(r, 200, idp) + one_forwarded_port(r)),
        # the tunnel listener: 404 while unpublished, the same edge rules as the direct listener once published
        *sp_tunnel_cases(reg, "sp", full=True),
        # the redirect listener knows them (the LAN's port 80)
        ("trusted", {"id": "sp-redir", "port": 8081, "host": SP, "target": "/login"},
         lambda r: expect(r, 308, location="https://specpulse.ai/login")),
    ]
    # the app's health endpoint: every spelling the matcher sees as /healthz, refused before the app
    health = SP_APP_HEALTH + ["//healthz", "///healthz/", "/healthz?x=1", "/%68ealthz", "/%68EALTHZ/", "/healthz/../healthz"]
    cases += [("trusted", direct(f"sp-health-{i}", SP, path), lambda r: not_backend(r, 404)) for i, path in enumerate(health)]
    cases += [("trusted", direct(f"sp-guard-{i}", SP, path), lambda r: not_backend(r, 404))
              for i, path in enumerate(p for p in SP_GUARDED if "healthz" in p)]
    cases += [("trusted", direct(f"sp-app-{i}", SP, path), lambda r, path=path: expect(r, 200, app) + target_kept(r, path))
              for i, path in enumerate(SP_APP_ROUTES)]
    # Keycloak: the allowlist, and every other path refused at the edge (master, consoles, other brokers, health)
    cases += [("trusted", direct(f"spa-ok-{i}", SPA, path), lambda r, path=path: expect(r, 200, idp, present=fwd(SPA))
               + target_kept(r, path)) for i, path in enumerate(SP_AUTH_ALLOWED)]
    refused = SP_AUTH_REFUSED + [
        "//realms/master/.well-known/openid-configuration", "/realms/m%61ster/.well-known/openid-configuration",
        "/realms/sp-login/.well-known/openid-configuration%3f", "/%61dmin/master/console/",
        f"/realms/sp-{HEX}/broker/centra%6c/endpoint/x", "/realms/sp-login/broker/google/endpoint/"]
    cases += [("trusted", direct(f"spa-no-{i}", SPA, path), lambda r: not_backend(r, 404)) for i, path in enumerate(refused)]
    cases += [("trusted", direct(f"spa-guard-{i}", SPA, path), lambda r: not_backend(r, 404))
              for i, path in enumerate(p for p in SP_GUARDED if "healthz" not in p)]
    # an encoded character that decodes to an allowed path is allowed, and Keycloak decodes it the same way
    cases.append(("trusted", direct("spa-enc-ok", SPA, "/realms/sp%2dlogin/.well-known/openid-configuration"),
                  lambda r: expect(r, 200, idp)))
    return cases


def sp_tunnel_cases(reg, label, full=False):
    """The two names on the tunnel listener. Unpublished (phase 3): unknown there, 404 before any client check.
    Published (phase 4): served for the client Cloudflare names, with the direct listener's path rules (health 404,
    Keycloak's allowlist, the raw-URI guard); `full` runs every allowlist case through the tunnel too."""
    W = "203.0.113.7"
    if not (render.published(reg, "specpulse-ai") or render.published(reg, "specpulse-ai-auth")):
        return [
            ("tunnel", tunnel(f"{label}-tun", SP), lambda r: not_backend(r, 404)),
            ("tunnel", tunnel(f"{label}-tun-auth", SPA, DISCOVERY), lambda r: not_backend(r, 404)),
            ("tunnel", tunnel(f"{label}-tun-http", SP, visitor='{"scheme":"http"}'), lambda r: not_backend(r, 404)),
            ("tunnel", tunnel(f"{label}-tun-noip", SP, cf_ip=None, visitor=None), lambda r: not_backend(r, 404)),
        ] + [("tunnel", tunnel(f"{label}-tun-var-{i}", v, DISCOVERY if v.lower().rstrip(".") == SPA else "/"),
              lambda r: not_backend(r, 404)) for i, v in enumerate(host_variants(SP) + host_variants(SPA))]
    if not (render.published(reg, "specpulse-ai") and render.published(reg, "specpulse-ai-auth")):
        raise RuntimeError("specpulse.ai and auth.specpulse.ai are published together or not at all")
    app, idp = reg["hosts"]["specpulse-ai"]["backend"]["url"], reg["hosts"]["specpulse-ai-auth"]["backend"]["url"]
    fwd = lambda host: {"Host": host, "X-Forwarded-Host": host, "X-Forwarded-Port": "443"}  # noqa: E731
    spoof = SPOOF + [["X-Forwarded-Port", "80"]]
    cases = [
        ("tunnel", tunnel(f"{label}-tun", SP, headers=spoof),
         lambda r: expect(r, 200, app, W, present=fwd(SP)) + forwarded_once(r, SP, W)),
        ("tunnel", tunnel(f"{label}-tun-auth", SPA, DISCOVERY, headers=spoof),
         lambda r: expect(r, 200, idp, W, present=fwd(SPA)) + forwarded_once(r, SPA, W)),
        ("tunnel", tunnel(f"{label}-tun-http", SP, "/login?x=1", visitor='{"scheme":"http"}'),
         lambda r: expect(r, 308, location="https://specpulse.ai/login?x=1")),
        ("tunnel", tunnel(f"{label}-tun-noip", SP, cf_ip=None), lambda r: not_backend(r, 400)),
        ("tunnel", tunnel(f"{label}-tun-health", SP, "/healthz"), lambda r: not_backend(r, 404)),
        ("tunnel", tunnel(f"{label}-tun-cache", SP, "/app"), lambda r: cached(r, SP, backend=app)),
        ("tunnel", tunnel(f"{label}-tun-cache-notransform", SP, "/app", headers=[["X-Test-Reply", "no-transform"]]),
         lambda r: cached(r, SP, "no-store, no-transform", backend=app)),
        ("tunnel", tunnel(f"{label}-tun-master", SPA, "/realms/master/.well-known/openid-configuration"),
         lambda r: not_backend(r, 404)),
        ("tunnel", tunnel(f"{label}-tun-admin", SPA, "/admin/master/console/"), lambda r: not_backend(r, 404)),
        ("tunnel", tunnel(f"{label}-tun-guard", SPA, "/realms/sp-login/%2e%2e/master/"), lambda r: not_backend(r, 404)),
        ("tunnel", signin_post(f"{label}-tun-callback", SP, listener="tunnel"),
         lambda r: signin_kept(r, app, SP, W) + forwarded_once(r, SP, W)),
    ]
    # the same names in upper case or with a trailing dot: refused, or routed with every rule of the canonical name
    # (its path rules, no-store, and one trusted value of each forwarded header)
    for i, v in enumerate(host_variants(SP)):
        cases += [
            ("tunnel", tunnel(f"{label}-tun-var-sp-{i}", v, headers=spoof), refused_or(
                lambda r: expect(r, 200, app, W) + same_host(r, SP) + forwarded_once(r, SP, W) + cache_policy(r, SP))),
            ("tunnel", tunnel(f"{label}-tun-var-sp-health-{i}", v, "/healthz"), refused_or(lambda r: not_backend(r, 404))),
        ]
    for i, v in enumerate(host_variants(SPA)):
        cases += [
            ("tunnel", tunnel(f"{label}-tun-var-spa-{i}", v, DISCOVERY, headers=spoof), refused_or(
                lambda r: expect(r, 200, idp, W) + same_host(r, SPA) + forwarded_once(r, SPA, W) + cache_policy(r, SPA))),
        ] + [("tunnel", tunnel(f"{label}-tun-var-spa-no-{i}-{j}", v, path), refused_or(lambda r: not_backend(r, 404)))
             for j, path in enumerate(["/realms/master/.well-known/openid-configuration", "/admin/master/console/",
                                       "/realms/sp-login/account", "/metrics"])]
    if full:
        cases += [("tunnel", tunnel(f"{label}-tun-ok-{i}", SPA, path), lambda r, path=path: expect(r, 200, idp, W)
                   + target_kept(r, path)) for i, path in enumerate(SP_AUTH_ALLOWED)]
        cases += [("tunnel", tunnel(f"{label}-tun-no-{i}", SPA, path), lambda r: not_backend(r, 404))
                  for i, path in enumerate(SP_AUTH_REFUSED + SP_GUARDED)]
        cases += [("tunnel", tunnel(f"{label}-tun-health-{i}", SP, path), lambda r: not_backend(r, 404))
                  for i, path in enumerate(SP_APP_HEALTH)]
    return cases


def by_agent_flag(reg, name, admitted):
    """The check of an agent-tier request to a host that may have agent_access: `admitted` with the flag, the edge's own
    403 without it. So the fixture follows the registry when the tier is closed (the three flags gone, no agent source:
    docs/runbooks/relay-agent-vm-edge-tier.md), and shows that the real Caddy then refuses the three hosts too."""
    return admitted if reg["hosts"][name].get("agent_access") else lambda r: not_backend(r, 403)


def suite_committed(reg):
    """The registry as committed (P2: every host tunnel-mode)."""
    be = lambda n: reg["hosts"][n]["backend"]["url"]  # noqa: E731
    T, U = CLIENT_IP["trusted"], CLIENT_IP["untrusted"]
    return [
        # direct listener, tunnel-mode host: LAN only, with the header policy
        ("trusted", direct("router-lan", "router.chifor.me", headers=SPOOF + CF_SPOOF),
         lambda r: expect(r, 200, be("router"), T, absent=["Cf-Ray", "Cf-Access-Jwt-Assertion", "Forwarded",
                                                            "True-Client-IP", "Remote-User", "Remote-Groups", "Cdn-Loop"],
                          present={"X-Forwarded-Host": "router.chifor.me"})),
        ("untrusted", direct("router-wan", "router.chifor.me"), lambda r: expect(r, 403)),
        # cluster tier (pods): router and relay admit it on the direct listener; every other host refuses it
        ("cluster", direct("router-cluster", "router.chifor.me"),
         lambda r: expect(r, 200, be("router"), CLIENT_IP["cluster"])),
        ("cluster", direct("relay-cluster", "relay.chifor.me"), lambda r: expect(r, 200, be("relay"), CLIENT_IP["cluster"])),
        ("cluster", direct("sso-cluster", "sso.chifor.me"), lambda r: expect(r, 403)),
        ("cluster", direct("git-cluster", "git.chifor.me"), lambda r: expect(r, 403)),
        ("cluster", direct("dsh-cluster", "dsh.chifor.me", headers=[["X-Test-Auth", "allow"]]), lambda r: not_backend(r, 403)),
        ("excluded", direct("router-gw", "router.chifor.me"), lambda r: expect(r, 403)),
        # agent tier (a Proxmox host's address: its Relay agent VMs behind SNAT, and the host itself): relay, git and
        # router admit it on the direct listener, with the peer as the client and the header policy, while they have
        # the flag; every other host refuses it, as do the admin surfaces, a restricted path and the HTTP redirect
        ("agent", direct("relay-agent", "relay.chifor.me", headers=SPOOF + CF_SPOOF), by_agent_flag(
            reg, "relay", lambda r: expect(r, 200, be("relay"), CLIENT_IP["agent"], absent=[
                "Cf-Ray", "Cf-Access-Jwt-Assertion", "Forwarded", "True-Client-IP", "Remote-User", "Cdn-Loop"],
                present={"X-Forwarded-Host": "relay.chifor.me"}))),
        ("agent", direct("git-agent", "git.chifor.me"), by_agent_flag(
            reg, "git", lambda r: expect(r, 200, be("git"), CLIENT_IP["agent"]))),
        ("agent", direct("router-agent", "router.chifor.me"), by_agent_flag(
            reg, "router", lambda r: expect(r, 200, be("router"), CLIENT_IP["agent"]))),
        ("agent", direct("sso-agent", "sso.chifor.me"), lambda r: not_backend(r, 403)),
        ("agent", direct("ntfy-agent", "ntfy.chifor.me"), lambda r: not_backend(r, 403)),
        ("agent", direct("id-agent", "id.chifor.me", "/realms/relay"), lambda r: not_backend(r, 403)),
        ("agent", direct("dsh-agent", "dsh.chifor.me", headers=[["X-Test-Auth", "allow"]]), lambda r: not_backend(r, 403)),
        ("agent", direct("proxmox-agent", "proxmox.chifor.me"), lambda r: not_backend(r, 403)),
        ("agent", direct("openbao-agent", "openbao.chifor.me"), lambda r: not_backend(r, 403)),
        ("agent", direct("specpulse-agent", "specpulse.chifor.me"), lambda r: not_backend(r, 403)),  # the private host
        ("agent", direct("vault-agent", "vault.chifor.me", "/api/sync"), lambda r: not_backend(r, 403)),
        ("agent", direct("vault-admin-agent", "vault.chifor.me", "/admin"), lambda r: not_backend(r, 403)),
        ("agent", {"id": "redir-agent", "port": 8081, "host": "relay.chifor.me", "target": "/"}, lambda r: expect(r, 403)),
        ("agent", direct("canary-agent", "edge-canary.chifor.me"),  # a direct host serves every source
         lambda r: [] if r.get("status") == 200 and f"peer={CLIENT_IP['agent']}" in r["body"] else [f"canary {r}"]),
        # ... and its refusal is one and the same everywhere: the bare 403, on every host the registry has that neither
        # admits the tier nor serves every source (a wildcard's names: apps-agent, suite_sandbox)
        *(("agent", direct(f"bare-{n}", render.fqdn(reg, n)), refused_to_agents(reg)) for n in sorted(reg["hosts"])
          if not (reg["hosts"][n].get("agent_access") or render.effective_mode(reg, n) == "direct"
                  or render.is_wildcard(reg, n))),
        # the two other tiers do not widen with it: a pod is still refused on git, the gateway's NAT source on relay
        ("excluded", direct("relay-gw", "relay.chifor.me"), lambda r: expect(r, 403)),
        ("excluded", direct("git-gw", "git.chifor.me"), lambda r: expect(r, 403)),
        ("untrusted", direct("git-wan", "git.chifor.me"), lambda r: expect(r, 403)),
        # automation (a dev-worker or CI runner): the LAN tier reaches tunnel-mode hosts, never admin surfaces
        ("automation", direct("router-automation", "router.chifor.me"),
         lambda r: expect(r, 200, be("router"), CLIENT_IP["automation"])),
        ("automation", direct("dsh-automation", "dsh.chifor.me", headers=[["X-Test-Auth", "allow"]]),
         lambda r: not_backend(r, 403)),
        ("automation", direct("dw1-automation", "dw1.chifor.me"), lambda r: not_backend(r, 403)),
        ("automation", direct("proxmox-automation", "proxmox.chifor.me"), lambda r: not_backend(r, 403)),
        ("automation", direct("vault-admin-automation", "vault.chifor.me", "/admin"), lambda r: not_backend(r, 403)),
        ("automation", direct("vault-automation", "vault.chifor.me", "/api/sync"), lambda r: expect(r, 200, be("vault"))),
        ("automation", {"id": "redir-automation", "port": 8081, "host": "router.chifor.me", "target": "/"},
         lambda r: expect(r, 308, location="https://router.chifor.me/")),
        ("trusted", direct("unknown", "nope.chifor.me"), lambda r: expect(r, 404)),
        ("trusted", direct("unknown-sni", "router.chifor.me", sni="other.example"),
         lambda r: [] if r.get("error") or r.get("status") in (200, 404) else [f"unexpected {r}"]),
        # SNI of one host, Host of another: routing and trust follow Host
        ("untrusted", direct("sni-mismatch", "dsh.chifor.me", sni="router.chifor.me"), lambda r: expect(r, 403)),
        # HTTPS backends: the public Host, and the configured SNI where the registry sets one
        ("trusted", direct("dw1-host-sni", "dw1.chifor.me"),
         lambda r: expect(r, 200, be("dw1"), T, present={"Host": "dw1.chifor.me"}, sni="dw1.chifor.me")),
        ("trusted", direct("proxmox-host", "proxmox.chifor.me"),
         lambda r: expect(r, 200, be("proxmox"), T, present={"Host": "proxmox.chifor.me"})),
        ("trusted", direct("openbao-host", "openbao.chifor.me"),
         lambda r: expect(r, 200, be("openbao"), T, present={"Host": "openbao.chifor.me"},
                          sni="openbao.openbao.svc.cluster.local")),
        # authelia host: anonymous, allowed (and what Authelia saw), denied (never reaches the backend)
        ("trusted", direct("dsh-anon", "dsh.chifor.me"), lambda r: expect(r, 302, location="sso.chifor.me")),
        ("trusted", direct("dsh-auth", "dsh.chifor.me", headers=[["X-Test-Auth", "allow"], ["Remote-User", "mallory"],
                                                                  ["CF-Connecting-IP", "6.6.6.6"]]),
         lambda r: expect(r, 200, be("dsh"), T, absent=["Remote-Extra"], present={
             "Remote-User": "alice", "Remote-Groups": "admins",
             "Remote-Name": f"cf={T};xff={T};proto=https;host=dsh.chifor.me"})),
        ("trusted", direct("dsh-nonadmin", "dsh.chifor.me", headers=[["X-Test-Auth", "deny"]]),
         lambda r: not_backend(r, 403)),
        # id: Keycloak realm guard
        ("trusted", direct("id-relay", "id.chifor.me", "/realms/relay/protocol/openid-connect/auth?redirect_uri=https%3A%2F%2Fx"),
         lambda r: expect(r, 200, be("id"))),
        ("trusted", direct("id-llmrouter", "id.chifor.me", "/realms/llm-router"), lambda r: expect(r, 200, be("id"))),
        ("trusted", direct("id-res", "id.chifor.me", "/resources/x/login.css"), lambda r: expect(r, 200, be("id"))),
        ("trusted", direct("id-master", "id.chifor.me", "/realms/master/"), lambda r: expect(r, 404)),
        ("trusted", direct("id-prefix", "id.chifor.me", "/realms/relayx/"), lambda r: expect(r, 404)),
        ("trusted", direct("id-root", "id.chifor.me", "/"), lambda r: expect(r, 404)),
        ("trusted", direct("id-dotdot", "id.chifor.me", "/realms/relay/../master/"), lambda r: expect(r, 404)),
        ("trusted", direct("id-enc", "id.chifor.me", "/realms/relay/%2e%2e/master/"), lambda r: expect(r, 404)),
        ("trusted", direct("id-enc-upper", "id.chifor.me", "/realms/relay/%2E%2E/master/"), lambda r: expect(r, 404)),
        ("trusted", direct("id-double", "id.chifor.me", "/realms/relay/%252e%252e/master/"), lambda r: expect(r, 404)),
        ("trusted", direct("id-semi", "id.chifor.me", "/realms/relay;x/"), lambda r: expect(r, 404)),
        ("trusted", direct("id-slash", "id.chifor.me", "/realms/relay%2f..%2fmaster/"), lambda r: expect(r, 404)),
        ("trusted", direct("id-dslash", "id.chifor.me", "//realms/master/"), lambda r: expect(r, 404)),
        # trueswarm media split
        ("trusted", direct("ts-media", "trueswarm.chifor.me", "/media/abc"),
         lambda r: expect(r, 200, "http://trueswarm-muse.trueswarm.svc.cluster.local:80")),
        ("trusted", direct("ts-upload", "trueswarm.chifor.me", "/api/v1/uploads/t1/content"),
         lambda r: expect(r, 200, "http://trueswarm-muse.trueswarm.svc.cluster.local:80")),
        ("trusted", direct("ts-deep", "trueswarm.chifor.me", "/media/abc/def"), lambda r: expect(r, 200, be("trueswarm"))),
        ("trusted", direct("ts-root", "trueswarm.chifor.me", "/"), lambda r: expect(r, 200, be("trueswarm"))),
        # vault: /admin is LAN-only on the direct listener; the rest follows the host's mode
        ("trusted", direct("vault-admin-lan", "vault.chifor.me", "/admin"), lambda r: expect(r, 200, be("vault"))),
        # the canary answers with the peer it saw
        ("trusted", direct("canary", "edge-canary.chifor.me"),
         lambda r: [] if r.get("status") == 200 and f"peer={T}" in r["body"] else [f"canary {r}"]),
        # tunnel listener
        ("tunnel", tunnel("tun-router", "router.chifor.me",
                          headers=[["Cf-Ray", "abc-OTP"], ["Cf-Access-Jwt-Assertion", "jwt"], ["X-Real-IP", "6.6.6.6"],
                                   ["Remote-User", "mallory"]]),
         lambda r: expect(r, 200, be("router"), "203.0.113.7", present={"Cf-Ray": "abc-OTP", "Cf-Access-Jwt-Assertion": "jwt"},
                          absent=["Remote-User"])),
        ("tunnel", tunnel("tun-no-ip", "router.chifor.me", cf_ip=None), lambda r: expect(r, 400)),
        ("tunnel", tunnel("tun-list", "router.chifor.me", cf_ip="1.2.3.4, 5.6.7.8"), lambda r: expect(r, 400)),
        ("tunnel", tunnel("tun-dup", "router.chifor.me", headers=[["CF-Connecting-IP", "5.6.7.8"]]), lambda r: expect(r, 400)),
        ("tunnel", tunnel("tun-garbage", "router.chifor.me", cf_ip="not-an-ip"), lambda r: expect(r, 400)),
        ("tunnel", tunnel("tun-bad-v4", "router.chifor.me", cf_ip="999.999.999.999"), lambda r: expect(r, 400)),
        ("tunnel", tunnel("tun-bad-v6", "router.chifor.me", cf_ip="1:2:3"), lambda r: expect(r, 400)),
        # forms Caddy's own parser would accept by stripping a port or a zone: refused by shape first
        ("tunnel", tunnel("tun-port", "router.chifor.me", cf_ip="203.0.113.9:443"), lambda r: not_backend(r, 400)),
        ("tunnel", tunnel("tun-zone", "router.chifor.me", cf_ip="fe80::1%eth0"), lambda r: not_backend(r, 400)),
        ("tunnel", tunnel("tun-brackets", "router.chifor.me", cf_ip="[2001:db8::1]"), lambda r: not_backend(r, 400)),
        ("tunnel", tunnel("tun-v6", "router.chifor.me", cf_ip="2001:db8::7"), lambda r: expect(r, 200, be("router"), "2001:db8::7")),
        ("tunnel", tunnel("tun-v4mapped", "router.chifor.me", cf_ip="::ffff:192.0.2.1"),
         lambda r: expect(r, 200, be("router")) + ([] if (echo_headers(r) or {}).get("cf-connecting-ip") in
                                                    ("192.0.2.1", "::ffff:192.0.2.1") else ["v4-mapped address not kept"])),
        ("tunnel", tunnel("tun-no-visitor", "router.chifor.me", visitor=None), lambda r: expect(r, 400)),
        ("tunnel", tunnel("tun-http", "router.chifor.me", "/x?y=1", visitor='{"scheme":"http"}'),
         lambda r: expect(r, 308, location="https://router.chifor.me/x?y=1")),
        ("tunnel", tunnel("tun-unknown", "nope.chifor.me"), lambda r: expect(r, 404)),
        ("tunnel", tunnel("tun-unknown-noip", "nope.chifor.me", cf_ip=None, visitor=None), lambda r: expect(r, 404)),
        ("tunnel", tunnel("tun-unknown-http", "nope.chifor.me", visitor='{"scheme":"http"}'), lambda r: expect(r, 404)),
        ("tunnel", tunnel("tun-vault-admin", "vault.chifor.me", "/admin"), lambda r: expect(r, 200, be("vault"))),
        ("tunnel", tunnel("tun-dsh-anon", "dsh.chifor.me"), lambda r: expect(r, 302, location="sso.chifor.me")),
        ("tunnel", tunnel("tun-dsh-auth", "dsh.chifor.me", headers=[["X-Test-Auth", "allow"]]),
         lambda r: expect(r, 200, be("dsh"), "203.0.113.7", present={
             "Remote-User": "alice", "Remote-Name": "cf=203.0.113.7;xff=203.0.113.7;proto=https;host=dsh.chifor.me"})),
        # a non-cloudflared peer on the tunnel port cannot choose its client address: the proxy
        # ignores its header (the peer is not a trusted proxy), so the client is the peer itself, and
        # "client equals peer" is exactly what the tunnel listener refuses. (In the cluster the
        # NetworkPolicy refuses the connection first: scripts/edge/netpol-check.sh.)
        ("untrusted", tunnel("tun-forged", "router.chifor.me", cf_ip="6.6.6.6"), lambda r: not_backend(r, 400)),
        # redirect listener and health
        ("trusted", {"id": "redir-lan", "port": 8081, "host": "router.chifor.me", "target": "/a?b=1"},
         lambda r: expect(r, 308, location="https://router.chifor.me/a?b=1")),
        ("trusted", {"id": "redir-unknown", "port": 8081, "host": "nope.chifor.me", "target": "/"}, lambda r: expect(r, 404)),
        ("untrusted", {"id": "redir-wan", "port": 8081, "host": "router.chifor.me", "target": "/"}, lambda r: expect(r, 403)),
        ("excluded", {"id": "redir-gw", "port": 8081, "host": "router.chifor.me", "target": "/"}, lambda r: expect(r, 403)),
        ("trusted", {"id": "health", "port": 8082, "host": "x", "target": "/healthz"}, lambda r: expect(r, 200)),
    ]


def sentinel_cases(reg):
    """Credentials and query strings on successful requests, both listeners, and sign-in data (Referer, cookies,
    a form body, the answer's Location and Set-Cookie)."""
    q = "/x?token=" + SENTINELS[3]
    hd = [["Authorization", "Bearer " + SENTINELS[2]], ["X-Api-Key", SENTINELS[1]],
          ["Cf-Access-Client-Secret", SENTINELS[4]]]
    router = reg["hosts"]["router"]["backend"]["url"]
    return [
        ("trusted", direct("log-direct", "router.chifor.me", q, headers=hd), lambda r: expect(r, 200)),
        ("tunnel", tunnel("log-tunnel", "router.chifor.me", q, headers=hd + [["Cf-Access-Jwt-Assertion", SENTINELS[0]]]),
         lambda r: expect(r, 200)),
        ("trusted", signin_post("log-signin", "router.chifor.me"), lambda r: signin_kept(r, router, "router.chifor.me")),
        ("trusted", signin_post("log-signin-sp", SP), lambda r: signin_kept(r, reg["hosts"]["specpulse-ai"]["backend"]["url"], SP)),
        ("cluster", signin_post("log-signin-spa", SPA, "/realms/sp-login/protocol/openid-connect/token"),
         lambda r: signin_kept(r, reg["hosts"]["specpulse-ai-auth"]["backend"]["url"], SPA)),
        ("tunnel", signin_post("log-signin-tun", "router.chifor.me", listener="tunnel"),
         lambda r: signin_kept(r, router, "router.chifor.me", "203.0.113.7")),
    ] + share_cases(reg) + history_cases(reg)


def share_cases(reg):
    """The nibe host's share links on both listeners, answered by the backend or by the edge's own 404: the access
    log writes each /share/REDACTED (check_share_logs)."""
    nibe = reg["hosts"]["nibe"]["backend"]["url"]
    link = "/share/" + SHARE_SENTINEL
    return [
        ("trusted", direct("log-share", NIBE, link), lambda r: expect(r, 200, nibe)),
        ("trusted", direct("log-share-q", NIBE, link + "?download=1"), lambda r: expect(r, 200, nibe)),
        ("trusted", direct("log-share-enc", NIBE, "/%73hare/" + SHARE_SENTINEL), lambda r: expect(r, 200, nibe)),
        ("trusted", direct("log-share-extra", NIBE, link + "/x"), lambda r: expect(r, 404)),
        # a stray slash before the link: the route matches with repeated slashes merged
        ("trusted", direct("log-share-gap", NIBE, "/share//" + SHARE_SENTINEL), lambda r: expect(r, 200, nibe)),
        # refused by the host's uri_guard (an encoded %), before routing
        ("trusted", direct("log-share-enc2", NIBE, "/share%252F" + SHARE_SENTINEL), lambda r: expect(r, 404)),
        # something between the segment and the link: no route, the edge's 404
        ("trusted", direct("log-share-deep", NIBE, "/share/x/" + SHARE_SENTINEL), lambda r: expect(r, 404)),
        # a uri past 1000 bytes, the link across byte 1000 and a long query after it
        ("trusted", direct("log-share-long", NIBE, "/share/" + "A" * 960 + SHARE_SENTINEL + "?q=" + "q" * 1200),
         lambda r: expect(r, 200, nibe)),
        # the hex digits encoded as well (past rule 1): the fallback writes it /REDACTED; refused by the uri_guard
        ("trusted", direct("log-share-hex", NIBE, "/%25%37%33hare/" + SHARE_SENTINEL), lambda r: expect(r, 404)),
        # what stays as it is: a segment one character short of a link, and nibe's own settings route
        ("trusted", direct("log-share-short", NIBE, SHARE_SHORT), lambda r: answered(r)),
        ("trusted", direct("log-share-settings", NIBE, "/api/settings/share/link"), lambda r: answered(r)),
        ("tunnel", tunnel("log-share-tun", NIBE, link), lambda r: expect(r, 200, nibe)),
    ]


SHARE_SHORT = "/share/" + "B" * 47
# nibe's history import: the route's request-body cap (hostnames.yaml max_body 25MiB, the app's own limit)
HISTORY_IMPORT = "/api/settings/history/import"
HISTORY_CAP = 25 * 1024 * 1024


def history_cases(reg):
    """nibe's admin history routes (v0.1.2) reach the app on both listeners; the import takes a body under its cap, and
    a declared length one byte over it is refused by the edge (413), on both listeners."""
    nibe = reg["hosts"]["nibe"]["backend"]["url"]
    small = "x" * 65536

    def echoed(r, body):
        errs = expect(r, 200, nibe)
        e = None if errs else echo(r)
        return errs or ([] if e and e["method"] == "POST" and e["body"] == body else ["the body did not reach the app"])

    return [
        ("trusted", direct("nibe-history", NIBE, "/api/settings/history"), lambda r: expect(r, 200, nibe)),
        ("trusted", direct("nibe-history-export", NIBE, "/api/settings/history/export"), lambda r: expect(r, 200, nibe)),
        ("trusted", dict(direct("nibe-history-import", NIBE, HISTORY_IMPORT), method="POST", body=small),
         lambda r: echoed(r, small)),
        ("tunnel", dict(tunnel("nibe-history-import-tun", NIBE, HISTORY_IMPORT), method="POST", body=small),
         lambda r: echoed(r, small)),
        # a declared length one byte over the cap, and no body: the edge answers 413 before it reads one (a client that
        # sent the body would see the connection closed under it)
        ("trusted", dict(direct("nibe-history-import-over", NIBE, HISTORY_IMPORT,
                                headers=[["Content-Length", str(HISTORY_CAP + 1)]]), method="POST"),
         lambda r: expect(r, 413)),
        ("tunnel", dict(tunnel("nibe-history-import-over-tun", NIBE, HISTORY_IMPORT,
                               headers=[["Content-Length", str(HISTORY_CAP + 1)]]), method="POST"),
         lambda r: expect(r, 413)),
        ("trusted", direct("nibe-history-other", NIBE, "/api/settings/history/x"), lambda r: expect(r, 404)),
    ]


def answered(res):
    """Any answer: the case is there for what the access log writes (check_share_logs)."""
    return [f"transport error {res['error']}"] if res.get("error") else []


def check_share_logs(text):
    """No share link's path segment in the proxy's output; the share requests' access-log entries read
    /share/REDACTED (the eight direct ones and the tunnel one) or, past rule 1, /REDACTED; the two that carry no link
    are written as sent (share_cases)."""
    redacted = {"direct": 0, "tunnel": 0}
    uris = set()
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        request = entry.get("request") or {}
        if str(entry.get("logger", "")).startswith("http.log.access") and request.get("host") == NIBE:
            uris.add(request.get("uri"))
            if request.get("uri") == "/share/REDACTED":
                redacted["direct" if "tls" in request else "tunnel"] += 1
    failures = check("the share path segment is in neither the access nor the error log", SHARE_SENTINEL not in text)
    failures += check("the share requests' access-log entries read /share/REDACTED, on both listeners",
                      redacted["direct"] >= 8 and redacted["tunnel"] >= 1, str(redacted))
    failures += check("a share link encoded past rule 1 is written /REDACTED", "/REDACTED" in uris)
    failures += check("a path with no link and nibe's settings route are written as sent",
                      {SHARE_SHORT, "/api/settings/share/link"} <= uris)
    return failures


APPS = "app1.c1.sandbox.chifor.me"  # one label under the Workbricks cell c1's wildcard (registry sandbox-c1-apps)
APPS_COOKIES = [["Cookie", f"wb_x={SIGNIN_SENTINELS[1]}"], ["X-Test-Reply", "oauth"]]
APPS_UPGRADE = [["Cookie", f"wb_x={SIGNIN_SENTINELS[1]}"], ["X-Test-Reply", "upgrade"]]
APPS_SITE_DATA = [["X-Test-Reply", "clear-site-data"]]
# what the echo's `X-Test-Reply: clear-site-data` (a 200) and `upgrade` (the 101) answers carry (edge_runtime/servers.py)
CLEAR_SITE_DATA = '"cookies", "storage"'
# Workbricks rule 12: every answer on an App host, of any status and from any component, carries a policy under which
# worker-src resolves to 'none', or App script could register a root-scoped service worker from a policy-less document
# of its own origin through a sibling frame. An answer without a policy gets APP_POLICY, the edge's own answers
# included; an upstream's own (the echo's `X-Test-Reply: csp` OWN_POLICY, or `weak-csp` WEAK_POLICY, which allows
# workers) arrives as sent. Either way WORKER_POLICY follows as a field of its own: a browser enforces every field, so
# it tightens any policy and never loosens one. One exception: the agent tier's bare 403 (refused_to_agents).
APP_POLICY = "default-src 'none'"
WORKER_POLICY = "worker-src 'none'"
EDGE_POLICIES = (APP_POLICY, WORKER_POLICY)


def _echo_constants():
    """The echo's own policies, from edge_runtime/servers.py (it runs in the backend containers; one definition)."""
    spec = importlib.util.spec_from_file_location("edge_runtime_servers", SUPPORT / "servers.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.OWN_POLICY, mod.WEAK_POLICY


OWN_POLICY, WEAK_POLICY = _echo_constants()
APPS_OWN_POLICY = [["X-Test-Reply", "csp"]]
APPS_WEAK_POLICY = [["X-Test-Reply", "weak-csp"]]
# Workbricks decision 0012, the cookie bomb: the apps listener reads request heads up to 1 MiB, so one App's ~700 KiB of
# domain cookies cannot make the others fail with 431. Go refuses a head past the limit plus 4 KiB before any handler
# runs. BOMB is past 1 MB plus that slack (so a limit of 1MB, not 1MiB, refuses it) and, with the rest of the head,
# short of 1 MiB; OVER_BOUND is past 1 MiB plus the slack. PROBE_HEAD is the ~700 KB live probe (the runbook's raw
# client), which the apps listener reads. The limit counts the request line too, so a long URL past it gets the same 431
# (LONG_TARGET). The direct listener keeps its 64 KB cap (64,000 bytes) for every other host and Authelia's buffers:
# DIRECT_OVER is just past it plus the slack (68,096), so its 431 is certain and nearly all of the head has been read when
# Go answers. A head far past the cap (the 700 KB probe) races that answer: Go closes with much of it unread, and the
# reset can reach the client before the 431 does (a ConnectionResetError, the intermittent failure of 2027-01-01).
BOMB, OVER_BOUND, PROBE_HEAD, DIRECT_OVER = 1_040_000, 1_060_000, 700_000, 70_000
LONG_TARGET = "/" + "x" * OVER_BOUND


def cookie_bomb(size):
    """A Cookie value of `size` bytes: 4 KB cookies joined as a browser joins them."""
    return "; ".join(f"wb{i}=" + "x" * 4090 for i in range(size // 4090 + 1))[:size]


def policy(res, want=EDGE_POLICIES):
    """The answer's Content-Security-Policy fields are exactly `want`, in order: on an App host the default (when the
    answer has none) or the upstream's own as sent (never replaced, never doubled), then worker-src 'none'; none on
    another host."""
    if res.get("error"):
        return [f"transport error {res['error']}"]
    got = res["headers"].get("content-security-policy", [])
    return [] if got == list(want) else [f"Content-Security-Policy {got} (want {list(want) or 'none'})"]


def go_431(res):
    """Go's own 431 (net/http, a head past the listener's limit plus 4 KiB), written before any handler runs: text/plain
    and no policy, at any limit. On an App host an OPEN exception to Workbricks rule 12 (ADR 0040, amendment
    2026-12-26): the apps listener raises the bar to 1 MiB, and no limit removes it. A head of cookies or a long URL
    reaches it."""
    errs = expect(res, 431)
    if errs:
        return errs
    kind = res["headers"].get("content-type", [])
    if not kind or not kind[0].startswith("text/plain"):
        errs.append(f"content-type {kind} (want Go's text/plain)")
    return errs + policy(res, [])


def go_options(res):
    """Go's own answer to `OPTIONS *` (net/http's server-wide OPTIONS handler, before any handler of the edge): 200, an
    empty body, no policy. A browser cannot send that request target (ADR 0040, amendment 2026-12-26)."""
    errs = not_backend(res, 200)
    if res.get("error"):
        return errs
    if res["body"]:
        errs.append(f"body {res['body'][:60]!r} is not empty")
    return errs + policy(res, [])


def own_error(res, status):
    """The edge's own answer to a failed request on an App host (its handle_errors): the error's status, with the
    status as its body, both policy fields and no Server. Not the echo's: its answers carry X-Test-Seq and a JSON
    object (the body "502" is JSON too, so not_backend cannot tell)."""
    if res.get("error"):
        return [f"transport error {res['error']}"]
    errs = ([] if res["status"] == status else [f"status {res['status']} != {status}"]) + policy(res)
    if res["body"] != str(status):
        errs.append(f"body {res['body'][:60]!r} != {str(status)!r}")
    for h in ("server", "x-test-seq"):
        if res["headers"].get(h):
            errs.append(f"{h} {res['headers'][h]} reached the client")
    return errs


def cookies_stripped(res, backend, host):
    """Through the router: the request's Cookie never reached it, and its Set-Cookie never reached the client, while
    the rest of its answer (status, Location) did."""
    errs = expect(res, 303, backend, CLIENT_IP["trusted"], absent=["Cookie"], present={"Host": host})
    if errs:
        return errs
    if res["headers"].get("set-cookie"):
        errs.append(f"Set-Cookie reached the client: {res['headers']['set-cookie']}")
    if not any(REPLY_SENTINELS[0] in v for v in res["headers"].get("location", [])):
        errs.append(f"Location changed: {res['headers'].get('location')}")
    return errs


def site_data_kept(res, backend, kept):
    """The echo's 200 with a Clear-Site-Data: on an App host the client never sees it, on any other host it arrives as
    sent. Its "cookies" type clears the cookies of the answer's registrable domain, chifor.me with every name under it,
    so an App that sent one would sign the browser out of every admin service."""
    errs = expect(res, 200, backend, CLIENT_IP["trusted"])
    if errs:
        return errs
    want, got = [CLEAR_SITE_DATA] if kept else [], res["headers"].get("clear-site-data", [])
    if got != want:
        errs.append(f"Clear-Site-Data {got} reached the client (want {want or 'none'})")
    return errs


def upgraded(res, kept, cookie_seen):
    """A 101 from the echo: whether its Set-Cookie and Clear-Site-Data reached the client (both or neither: they are
    one host's rule), and whether the request's Cookie reached it."""
    if res.get("error"):
        return [f"transport error {res['error']}"]
    if res["status"] != 101:
        return [f"status {res['status']} != 101 (body {res['body'][:120]!r})"]
    errs = []
    for h in ("set-cookie", "clear-site-data"):
        if bool(res["headers"].get(h)) != kept:
            errs.append(f"{h} on the 101: {res['headers'].get(h)} (want {'one' if kept else 'none'})")
    if res["headers"].get("x-test-cookie") != [cookie_seen]:
        errs.append(f"the backend saw Cookie {res['headers'].get('x-test-cookie')} (want {cookie_seen})")
    return errs


def suite_sandbox(reg):
    """*.c1.sandbox.chifor.me: any one label goes to the cell's sandbox-router, on its own pair by SNI, for the admin
    tier only on the direct listener, with no cookie either way; nothing else under the zone is served, and the tunnel
    listener does not know it. Every answer there carries a policy (APP_POLICY or the router's own) and worker-src
    'none', the edge's 403s, 404s and redirects included (its 502 with the router down: the "fail" stage, apps-502;
    its 503 and 504: availability's "outage" stage, apps-503 and apps-504), but for the agent tier's bare 403. On the
    apps listener, a head of up to 1 MiB is read; the direct listener serves no App (its catch-all's 404, with the
    policy) and keeps its 64 KB cap; the apps listener serves no other host."""
    router = reg["hosts"]["sandbox-c1-apps"]["backend"]["url"]
    other = reg["hosts"]["router"]["backend"]["url"]
    T = CLIENT_IP["trusted"]
    deep = "a.b.c1.sandbox.chifor.me"
    return [
        ("trusted", direct("apps-lan", APPS, headers=SPOOF + CF_SPOOF),
         lambda r: expect(r, 200, router, T, absent=["Cf-Ray", "Forwarded", "Remote-User"],
                          present={"Host": APPS, "X-Forwarded-Host": APPS}) + served(r, "sandbox-c1") + policy(r)),
        # the router's own policy arrives as sent, and so does one that allows workers, each with worker-src 'none'
        # beside it; its answer without one gets the default, a 5xx of its own included; router.chifor.me, not an App
        # host, gets none and keeps a weak one as sent, so neither field is the whole edge's
        ("trusted", direct("apps-own-policy", APPS, headers=APPS_OWN_POLICY),
         lambda r: expect(r, 200, router) + policy(r, [OWN_POLICY, WORKER_POLICY])),
        ("trusted", direct("apps-weak-policy", APPS, headers=APPS_WEAK_POLICY),
         lambda r: expect(r, 200, router) + policy(r, [WEAK_POLICY, WORKER_POLICY])),
        ("trusted", direct("apps-weak-policy-control", "router.chifor.me", headers=APPS_WEAK_POLICY),
         lambda r: expect(r, 200, other) + policy(r, [WEAK_POLICY])),
        ("trusted", direct("apps-upstream-502", APPS, headers=[["X-Test-Reply", "502"]]),
         lambda r: expect(r, 502, router) + policy(r)),
        ("trusted", direct("apps-policy-control", "router.chifor.me"), lambda r: expect(r, 200, other) + policy(r, [])),
        # the cookie bomb (decision 0012): ~1 MB of cookies reach the edge, none the router; past 1 MiB, Go's own 431,
        # with no policy (the open exception to rule 12), and the same for a URL that long
        ("trusted", direct("apps-cookie-bomb", APPS, headers=[["Cookie", cookie_bomb(BOMB)]]),
         lambda r: expect(r, 200, router, absent=["Cookie"]) + policy(r)),
        ("trusted", direct("apps-head-bound", APPS, headers=[["Cookie", cookie_bomb(OVER_BOUND)]]), go_431),
        ("trusted", direct("apps-long-url", APPS, LONG_TARGET), go_431),
        # `OPTIONS *` is Go's too, before the edge's route: 200, empty, no policy
        ("trusted", dict(direct("apps-options-star", APPS, "*"), method="OPTIONS"), go_options),
        # the live probe from outside the admin tier: read, then refused by the tier with the policy, not a 431
        ("automation", direct("apps-probe-head", APPS, headers=[["Cookie", cookie_bomb(PROBE_HEAD)]]),
         lambda r: not_backend(r, 403) + policy(r)),
        # the direct listener (the VIP .51) serves no App: its catch-all's 404 with the policy, on the base pair, asked by
        # the App's name or, as smoke.py asks from outside the LAN tier, by a name that pair covers with the App's as the
        # Host; a head just past its 64 KB cap gets Go's 431 there, its cap unchanged (DIRECT_OVER, not the 700 KB probe)
        ("trusted", direct("apps-on-direct", APPS, port=DIRECT_PORT),
         lambda r: not_backend(r, 404) + served(r, "edge-wildcard") + policy(r)),
        ("agent", direct("apps-on-direct-by-host", APPS, port=DIRECT_PORT, sni="edge-smoke-unknown.chifor.me"),
         lambda r: not_backend(r, 404) + served(r, "edge-wildcard") + policy(r)),
        ("untrusted", direct("apps-on-direct-by-host-wan", APPS, port=DIRECT_PORT, sni="edge-smoke-unknown.chifor.me"),
         lambda r: not_backend(r, 404) + served(r, "edge-wildcard") + policy(r)),
        ("trusted", direct("apps-on-direct-head", APPS, port=DIRECT_PORT,
                           headers=[["Cookie", cookie_bomb(DIRECT_OVER)]]), go_431),
        ("trusted", direct("router-on-direct-head", "router.chifor.me", headers=[["Cookie", cookie_bomb(DIRECT_OVER)]]),
         lambda r: expect(r, 431)),
        # the apps listener serves no other host: its catch-all's 404 with the policy, by SNI or by Host
        ("trusted", direct("router-on-apps", "router.chifor.me", port=APPS_PORT),
         lambda r: not_backend(r, 404) + served(r, "edge-wildcard") + policy(r)),
        ("trusted", direct("router-on-apps-by-host", "router.chifor.me", sni=APPS),
         lambda r: not_backend(r, 404) + served(r, "sandbox-c1") + policy(r)),
        ("trusted", direct("apps-probe", render.probe_name(reg, "sandbox-c1-apps")),
         lambda r: expect(r, 200, router) + served(r, "sandbox-c1")),
        ("trusted", direct("apps-cookies", APPS, headers=APPS_COOKIES), lambda r: cookies_stripped(r, router, APPS)),
        # the router's Clear-Site-Data never reaches the browser; router.chifor.me (no strip_cookies) passes it, so the
        # case can fail
        ("trusted", direct("apps-site-data", APPS, headers=APPS_SITE_DATA), lambda r: site_data_kept(r, router, False)),
        ("trusted", direct("apps-site-data-control", "router.chifor.me", headers=APPS_SITE_DATA),
         lambda r: site_data_kept(r, reg["hosts"]["router"]["backend"]["url"], True)),
        # an Upgrade (a WebSocket handshake): the 101 carries no Set-Cookie or Clear-Site-Data either, and the Cookie
        # never reaches the router; the same exchange with router.chifor.me keeps all three, so the case can fail
        ("trusted", dict(direct("apps-upgrade", APPS, headers=APPS_UPGRADE), upgrade=True),
         lambda r: upgraded(r, kept=False, cookie_seen="absent")),
        ("trusted", dict(direct("apps-upgrade-control", "router.chifor.me", headers=APPS_UPGRADE), upgrade=True),
         lambda r: upgraded(r, kept=True, cookie_seen="present")),
        ("automation", direct("apps-automation", APPS), lambda r: not_backend(r, 403) + policy(r)),
        ("excluded", direct("apps-gw", APPS), lambda r: not_backend(r, 403) + policy(r)),
        ("untrusted", direct("apps-wan", APPS, headers=SPOOF), lambda r: not_backend(r, 403) + policy(r)),
        ("cluster", direct("apps-cluster", APPS), lambda r: not_backend(r, 403) + policy(r)),
        # the agent source (a Proxmox host's address): refused here with the tier and without it. With it, by the bare
        # 403 that it gets on every host, the one answer here without a policy: no App page is ever served to it
        ("agent", direct("apps-agent", APPS), refused_to_agents(reg, policy)),
        ("tunnel", tunnel("apps-tun", APPS, headers=APPS_COOKIES), lambda r: not_backend(r, 404)),
        # one label only: two labels down, and the wildcard's own base, are unknown names on the catch-all's pair; its
        # 404, which also answers the Apps' names until their pair is active, carries the policy
        ("trusted", direct("apps-deep", deep), lambda r: not_backend(r, 404) + served(r, "edge-wildcard") + policy(r)),
        ("trusted", direct("apps-base", "c1.sandbox.chifor.me"), lambda r: not_backend(r, 404) + policy(r)),
        # the redirect listener's answers on an App host carry it too, its 308 and its 403, and its 404 for every
        # other name under the apps domain, its base and two labels down, as on :8443; another host's 308 does not
        ("trusted", {"id": "apps-redir", "port": 8081, "host": APPS, "target": "/x"},
         lambda r: expect(r, 308, location=f"https://{APPS}/x") + policy(r)),
        ("untrusted", {"id": "apps-redir-wan", "port": 8081, "host": APPS, "target": "/x"},
         lambda r: not_backend(r, 403) + policy(r)),
        ("agent", {"id": "apps-redir-agent", "port": 8081, "host": APPS, "target": "/x"},
         lambda r: not_backend(r, 403) + policy(r)),
        ("trusted", {"id": "apps-redir-base", "port": 8081, "host": "c1.sandbox.chifor.me", "target": "/x"},
         lambda r: not_backend(r, 404) + policy(r)),
        ("trusted", {"id": "apps-redir-deep", "port": 8081, "host": deep, "target": "/x"},
         lambda r: not_backend(r, 404) + policy(r)),
        ("trusted", {"id": "apps-redir-control", "port": 8081, "host": "router.chifor.me", "target": "/x"},
         lambda r: expect(r, 308, location="https://router.chifor.me/x") + policy(r, [])),
    ]


PAGES = render.OUTPUT.parent / "pages"
BROWSER = [["Accept", "text/html"]]
PRIVATE_SP = "specpulse.chifor.me"
APP_KEY, AUTH_KEY = "specpulse-ai", "specpulse-ai-auth"


def unavailable(r, host, html=False, planned=False, refresh=False, head=False):
    """Check the wire response, including the body of machine errors (also JSON, like the echo)."""
    import base64
    import hashlib
    page = (PAGES / ("maintenance.html" if planned else "unavailable.html")).read_text(encoding="utf-8")
    style, = re.findall(r"<style>(.*?)</style>", page, re.S)
    sha = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
    reason = "temporarily_unavailable" if host == SPA else "busy"
    want = {"content-type": ["text/html; charset=utf-8" if html else "application/json"],
            "cache-control": ["no-store"], "retry-after": ["60"], "x-content-type-options": ["nosniff"],
            "referrer-policy": ["no-referrer"], "refresh": ["60"] if refresh else [],
            "content-security-policy": [f"default-src 'none'; style-src 'sha256-{sha}'; base-uri 'none'; "
                                        "form-action 'none'; frame-ancestors 'none'"],
            "server": [], "age": [], "content-range": [], "location": [], "x-test-seq": []}
    h = r.get("headers", {})
    problems = [f"{k}={h.get(k)}" for k, v in want.items() if h.get(k, []) != v]
    if r.get("status") != 503:
        problems.append(f"status {r.get('status', r.get('error'))}")
    if r.get("body") != ("" if head else page if html else json.dumps({"error": reason})):
        problems.append("wrong body")
    return problems


def project(*keys):
    """Kubelet projects key symlinks through an atomically replaced ..data link."""
    docker("exec", f"{P}-proxy", "sh", "-ec", """
        cd /etc/edge-maintenance
        next=$(mktemp -d ..projection.XXXXXX)
        for key do touch "$next/$key"; done
        ln -s "$next" ..tmp
        mv -Tf ..tmp ..data
        for key do test -L "$key" || ln -s "..data/$key" "$key"; done
        for key in specpulse-ai specpulse-ai-auth; do test -e "$key" || rm -f "$key"; done
    """, "project", *keys)


def failures_count():
    # EdgeUpstreamErrors sums the histogram _count series by server, code=~"5..".
    metrics = docker("exec", f"{P}-proxy", "wget", "-qO-", "http://localhost:9180/metrics").stdout
    totals = {}
    for line in metrics.splitlines():
        if line.startswith("caddy_http_request_duration_seconds_count{"):
            labels = dict(re.findall(r'(\w+)="([^"]*)"', line))
            if re.fullmatch("5..", labels["code"]):
                key = (labels["server"], labels["code"])
                totals[key] = totals.get(key, 0) + float(line.split()[-1])
    return totals


def counted(fx, label, request, check_reply, code):
    before = failures_count()
    failures = run_suite(fx, label, [("tunnel", request, check_reply)])
    after = failures_count()
    delta = {k: v - before.get(k, 0) for k, v in after.items() if v != before.get(k, 0)}
    return failures + check(label + " 5xx counter", delta == {("tunnel", code): 1}, str(delta))


def unavailable_cases(reg, planned):
    cases = json.loads((PAGES / "navigation-cases.json").read_text())
    cases += [dict(method="GET", path="/", headers=BROWSER + [h], edge=True)
              for h in (["Range", "bytes=99999-"], ["If-None-Match", "*"])]
    cases.append(dict(method="GET", path="/", headers=BROWSER + [["X-SpecPulse-Navigate", ""]], edge=False))
    result = []
    for src, fn, host in [("automation", direct, SP), ("tunnel", tunnel, SP), ("trusted", direct, PRIVATE_SP)]:
        if planned and host == PRIVATE_SP:
            continue
        for i, c in enumerate(cases):
            nav = c["edge"] and c["method"] in ("GET", "HEAD") and not c["path"].startswith("/auth/")
            req = dict(fn(f"{host}-{i}", host, c["path"], headers=c["headers"]), method=c["method"])
            result.append((src, req, functools.partial(unavailable, host=host, html=c["edge"], planned=planned,
                                                       refresh=nav, head=c["method"] == "HEAD")))
    # Reuse every path refusal from the ordinary suite, but send from a peer without a bypass.
    for _, req, chk in suite_specpulse(reg):
        if req["id"].startswith(("sp-health-", "sp-guard-", "spa-no-", "spa-guard-")):
            result.append(("automation", req, chk))
            result.append(("tunnel", tunnel(req["id"], req["host"], req["target"]), chk))
    result.extend([
        ("untrusted", direct("wan", SP), lambda r: not_backend(r, 403)),
        ("excluded", direct("excluded", SPA, DISCOVERY), lambda r: not_backend(r, 403)),
        ("automation", direct("private", PRIVATE_SP), lambda r: not_backend(r, 403)),
        ("tunnel", tunnel("private", PRIVATE_SP), lambda r: not_backend(r, 404)),
        ("untrusted", direct("wrong-sni", SP, sni="router.chifor.me"), lambda r: not_backend(r, 403)),
        ("automation", direct("host-not-sni", SP, sni="router.chifor.me", headers=BROWSER),
         lambda r: unavailable(r, SP, True, planned, refresh=True)),
    ])
    return result


def availability(fx, reg):
    app = reg["hosts"][APP_KEY]["backend"]["url"]
    auth = reg["hosts"][AUTH_KEY]["backend"]["url"]
    login = tunnel("document", SP, "/login", headers=BROWSER)
    discovery = tunnel("discovery", SPA, DISCOVERY, headers=BROWSER)
    planned = functools.partial(unavailable, host=SP, html=True, planned=True, refresh=True)
    identity = functools.partial(unavailable, host=SPA, planned=True)
    ok = lambda r: expect(r, 200, app)
    failures = counted(fx, "app 503", tunnel("upstream", SP, headers=[["X-Test-Reply", "503"]]),
                       lambda r: expect(r, 503, app), "503")
    failures += run_suite(fx, "upstream", [
        ("trusted", direct(f"app-{n}", SP, headers=BROWSER + [["X-Test-Reply", str(n)]]),
         lambda r, n=n: expect(r, n, app)) for n in (502, 503, 504)] + [
        ("trusted", direct("reset", SP, headers=BROWSER + [["X-Test-Reply", "reset"]]),
         lambda r: unavailable(r, SP, True, refresh=True)),
        ("trusted", direct("interrupted", SP, headers=BROWSER + [["X-Test-Reply", "interrupt"]]),
         lambda r: [] if r.get("status") == 200 and r["body"] == "x" * 32768 else ["changed interrupted reply"])])
    project(APP_KEY)
    failures += counted(fx, "scheduled", login, planned, "503")
    failures += run_suite(fx, "app only", [("tunnel", discovery, lambda r: expect(r, 200, auth))])
    project(AUTH_KEY)
    failures += run_suite(fx, "auth only", [("tunnel", discovery, identity), ("tunnel", login, ok)])
    project()
    project(APP_KEY, AUTH_KEY)
    machine = [DISCOVERY] + ["/realms/sp-login/protocol/openid-connect/" + x for x in ("certs", "token", "userinfo")]
    bypass = [("trusted", direct("admin", SP), ok), ("cluster", direct("cluster", SP), ok),
              ("trusted", direct("private", PRIVATE_SP), lambda r: expect(r, 200, reg["hosts"]["specpulse"]["backend"]["url"]))]
    for i, path in enumerate(machine):
        method = "POST" if path.endswith("/token") else "GET"
        bypass.append(("cluster", dict(direct(f"internal-{i}", SPA, path), method=method), lambda r: expect(r, 200, auth)))

    def identity_cases(scheduled):
        cases = []
        for i, path in enumerate([*machine, "/resources/example/login/style.css"]):
            method = "POST" if path.endswith("/token") else "GET"
            req = dict(tunnel(f"machine-{i}", SPA, path, headers=BROWSER), method=method)
            cases.append(("tunnel", req, functools.partial(unavailable, host=SPA, planned=scheduled)))
        for path in ("/realms/sp-login/login-actions/authenticate", "/realms/sp-login/broker/google/endpoint"):
            cases.append(("tunnel", tunnel(path, SPA, path, headers=BROWSER),
                          functools.partial(unavailable, host=SPA, html=True, planned=scheduled)))
        return cases

    failures += run_suite(fx, "bypass", bypass)
    seq = lambda: int(fx.request("trusted", [direct("seq", SP)])[0]["headers"]["x-test-seq"][0])
    before = seq()
    failures += run_suite(fx, "scheduled", unavailable_cases(reg, True) + identity_cases(True))
    failures += check("no backend traffic during maintenance", seq() == before + 1)
    project()
    failures += run_suite(fx, "reopen", [("tunnel", login, ok), ("tunnel", discovery, lambda r: expect(r, 200, auth))])

    # Same generated routes with a refused port and fixture-only Caddy errors.
    fx.start_proxy(reg, faults=True)
    failures += counted(fx, "refused port", login, lambda r: unavailable(r, SP, True, refresh=True), "502")
    failures += check("connection refusal keeps the upstream target and safe cause",
                      handled_logged(fx.logs(), SP, cause="refused", target="127.0.0.1:1"))
    failures += run_suite(fx, "outage", unavailable_cases(reg, False) + identity_cases(False) + [
        ("tunnel", tunnel(f"synthetic-{n}", SP, f"/fixture-{n}", headers=BROWSER),
         lambda r: unavailable(r, SP, True, refresh=True)) for n in (503, 504)])
    for code in (503, 504):
        failures += check(f"synthetic error {code} reached the error route", handled_logged(fx.logs(), SP, original=code))
    # an App host's error route answers every status, not only the 502, with both policy fields (rule 12)
    failures += run_suite(fx, "apps outage", [
        ("trusted", direct(f"apps-{n}", APPS, f"/fixture-{n}"), lambda r, n=n: own_error(r, n)) for n in (503, 504)])
    for code in (503, 504):
        failures += check(f"an App host's error {code} is logged as answered",
                          handled_logged(fx.logs(), APPS, status=code, original=code))
    project(APP_KEY, AUTH_KEY)
    failures += run_suite(fx, "offline bypass", [
        ("trusted", direct("admin", SP, headers=BROWSER), planned),
        ("cluster", direct("cluster", SPA, machine[0], headers=BROWSER), identity),
        ("cluster", direct("internal", SP, headers=BROWSER), planned)])
    return failures


def failure_cases():
    """The same credentials on failing requests: Caddy writes error logs (forward-auth unreachable, upstream
    unreachable), with the sign-in data on one of them."""
    q = "/x?token=" + SENTINELS[3]
    hd = [["Authorization", "Bearer " + SENTINELS[2]], ["X-Api-Key", SENTINELS[1]],
          ["Cf-Access-Client-Secret", SENTINELS[4]]]
    return [
        ("trusted", direct("log-authfail", "dsh.chifor.me", q, headers=hd + [["X-Test-Auth", "allow"]]),
         lambda r: expect(r, 502)),
        ("tunnel", tunnel("log-authfail-tun", "dsh.chifor.me", q,
                          headers=hd + [["X-Test-Auth", "allow"], ["Cf-Access-Jwt-Assertion", SENTINELS[0]]]),
         lambda r: expect(r, 502)),
        ("trusted", direct("log-upstreamfail", "router.chifor.me", q, headers=hd), lambda r: expect(r, 502)),
        ("tunnel", tunnel("log-upstreamfail-tun", "router.chifor.me", q,
                          headers=hd + [["Cf-Access-Jwt-Assertion", SENTINELS[0]]]), lambda r: expect(r, 502)),
        ("trusted", signin_post("log-signin-fail", "router.chifor.me"), lambda r: expect(r, 502)),
        # the new hosts' failing callbacks: query, Referer, cookie and body sentinels on an upstream error
        ("trusted", signin_post("log-signin-fail-sp", SP, f"/auth/callback?state={SENTINELS[3]}"),
         lambda r: unavailable(r, SP)),
        ("cluster", signin_post("log-signin-fail-spa", SPA,
                                f"/realms/sp-login/protocol/openid-connect/token?code={SENTINELS[3]}"),
         lambda r: unavailable(r, SPA)),
    ]


def sp_tunnel_log_cases(reg, failing=False):
    """Both SpecPulse hosts' sign-in requests through the published tunnel, a code or state in the query: the app's
    callback and Keycloak's broker endpoint. Answered (the 303, its Location and Set-Cookie), or with `failing` an
    upstream error (the echo stopped)."""
    W = "203.0.113.7"
    cases = [(SP, "specpulse-ai", f"/auth/callback?state={SENTINELS[3]}"),
             (SPA, "specpulse-ai-auth", f"/realms/sp-login/broker/google/endpoint?code={SENTINELS[3]}")]
    return [("tunnel", signin_post(f"log-tun-{key}{'-fail' if failing else ''}", host, target, listener="tunnel"),
             (lambda r, host=host: unavailable(r, host)) if failing else
             (lambda r, host=host, key=key: signin_kept(r, reg["hosts"][key]["backend"]["url"], host, W)))
            for host, key, target in cases]


def check_sp_tunnel_logs(fx, reg):
    """On the proxy running now, which publishes both SpecPulse hosts: their sign-in requests through the tunnel,
    answered and failing, leave no sentinel in its logs, and reach its access log. The proxy's
    logs hold every request of its stage, so the stage's other tunnel callbacks are covered too."""
    failures = run_suite(fx, "tunnel-logs", sp_tunnel_log_cases(reg))
    docker("stop", f"{P}-echo")
    try:
        failures += run_suite(fx, "tunnel-logs", sp_tunnel_log_cases(reg, failing=True))
    finally:
        docker("start", f"{P}-echo")
        time.sleep(1)
    text = fx.logs()
    leaked = [s for s in SENTINELS + SIGNIN_SENTINELS + REPLY_SENTINELS if s in text]
    failures += check("no query, Referer, cookie or reply sentinel in the logs of the published tunnel", not leaked,
                      f"leaked {leaked}" if leaked else "")
    failures += check("the access log has both hosts' tunnel sign-in requests, the query redacted",
                      all(tunnel_logged(text, host, target.split("?")[0]) for host, target in
                          ((c["host"], c["target"]) for _, c, _ in sp_tunnel_log_cases(reg))))
    failures += check("the access log has both hosts' handled tunnel failures",
                      all(handled_logged(text, host) for host in (SP, SPA)))
    return failures


def variant_direct(reg):
    r = copy.deepcopy(reg)
    r["edge_default"] = "direct"
    r["hosts"]["test-private"] = {"exposure": "private", "auth": "native", "access_gated": False, "lan_dns": False,
                                  "backend": {"url": "http://private.example.svc:80"}, "smoke": {"status": 200}}
    for rp in r["hosts"]["vault"]["restricted_paths"]:
        rp["exposure"] = "private"  # P7's shape: /admin private, never through the tunnel
    errors = render.validate(r)
    if errors:
        raise RuntimeError(f"direct variant invalid: {errors}")
    return r


def suite_direct(reg):
    be = lambda n: reg["hosts"][n]["backend"]["url"]  # noqa: E731
    T, U = CLIENT_IP["trusted"], CLIENT_IP["untrusted"]
    return [
        ("untrusted", direct("d-router-wan", "router.chifor.me", headers=SPOOF + CF_SPOOF),
         lambda r: expect(r, 200, be("router"), U, absent=["Cf-Ray", "Cf-Access-Jwt-Assertion", "Remote-User"])),
        ("excluded", direct("d-router-gw", "router.chifor.me"), lambda r: expect(r, 200, be("router"), CLIENT_IP["excluded"])),
        # access-gated hosts stay pinned to the tunnel: still LAN-only on the direct listener
        ("untrusted", direct("d-dsh-wan", "dsh.chifor.me"), lambda r: expect(r, 403)),
        ("untrusted", direct("d-proxmox-wan", "proxmox.chifor.me"), lambda r: expect(r, 403)),
        ("untrusted", direct("d-dw1-wan", "dw1.chifor.me", headers=[["Cf-Access-Jwt-Assertion", "forged"]]), lambda r: expect(r, 403)),
        # private host: trusted peers only, never through the tunnel
        ("trusted", direct("d-priv-lan", "test-private.chifor.me"), lambda r: expect(r, 200, "http://private.example.svc:80", T)),
        ("untrusted", direct("d-priv-wan", "test-private.chifor.me", headers=SPOOF), lambda r: expect(r, 403)),
        ("excluded", direct("d-priv-gw", "test-private.chifor.me"), lambda r: expect(r, 403)),
        ("automation", direct("d-priv-automation", "test-private.chifor.me"), lambda r: not_backend(r, 403)),
        # the agent tier never reaches a private host or a restricted path, whatever the mode; a direct host is public
        ("agent", direct("d-priv-agent", "test-private.chifor.me"), lambda r: not_backend(r, 403)),
        ("agent", direct("d-dsh-agent", "dsh.chifor.me", headers=[["X-Test-Auth", "allow"]]), lambda r: not_backend(r, 403)),
        ("agent", direct("d-vault-admin-agent", "vault.chifor.me", "/admin"), lambda r: not_backend(r, 403)),
        ("agent", direct("d-vault-agent", "vault.chifor.me", "/api/sync"), lambda r: expect(r, 200, be("vault"))),
        ("automation", direct("d-router-automation", "router.chifor.me"),
         lambda r: expect(r, 200, be("router"), CLIENT_IP["automation"])),
        ("tunnel", tunnel("d-priv-tun", "test-private.chifor.me"), lambda r: expect(r, 404)),
        # vault direct: /admin private now - LAN-only on the direct listener, 404 through the tunnel
        ("untrusted", direct("d-vault", "vault.chifor.me", "/api/sync"), lambda r: expect(r, 200, be("vault"))),
        ("untrusted", direct("d-vault-admin", "vault.chifor.me", "/admin"), lambda r: expect(r, 403)),
        ("untrusted", direct("d-vault-admin2", "vault.chifor.me", "/admin/users"), lambda r: expect(r, 403)),
        ("untrusted", direct("d-vault-ADMIN", "vault.chifor.me", "/ADMIN"), lambda r: expect(r, 403)),
        ("untrusted", direct("d-vault-dslash", "vault.chifor.me", "//admin"), lambda r: expect(r, 403)),
        ("untrusted", direct("d-vault-enc", "vault.chifor.me", "/%61dmin"), lambda r: expect(r, 403)),
        ("untrusted", direct("d-vault-dot", "vault.chifor.me", "/./admin"), lambda r: expect(r, 404)),
        ("untrusted", direct("d-vault-dotdot", "vault.chifor.me", "/x/../admin"), lambda r: expect(r, 404)),
        ("untrusted", direct("d-vault-enc-dot", "vault.chifor.me", "/x/%2e%2e/admin"), lambda r: expect(r, 404)),
        ("excluded", direct("d-vault-admin-gw", "vault.chifor.me", "/admin"), lambda r: expect(r, 403)),
        ("trusted", direct("d-vault-admin-lan", "vault.chifor.me", "/admin"), lambda r: expect(r, 200, be("vault"))),
        ("tunnel", tunnel("d-vault-admin-tun", "vault.chifor.me", "/admin"), lambda r: expect(r, 404)),
        ("tunnel", tunnel("d-vault-admin-tun2", "vault.chifor.me", "/Admin/x"), lambda r: expect(r, 404)),
        ("tunnel", tunnel("d-vault-tun", "vault.chifor.me", "/api/sync"), lambda r: expect(r, 200, be("vault"))),
        ("untrusted", direct("d-canary", "edge-canary.chifor.me"),
         lambda r: [] if r.get("status") == 200 and f"peer={U}" in r["body"] else [f"canary {r}"]),
        # the specpulse.ai names stay pinned to the tunnel: still LAN and cluster only on the direct listener
        *suite_specpulse_pinned(reg, "d"),
    ]


def suite_specpulse_pinned(reg, label):
    """What a global switch must not change for the two tunnel-pinned names (published or not)."""
    app, idp = reg["hosts"]["specpulse-ai"]["backend"]["url"], reg["hosts"]["specpulse-ai-auth"]["backend"]["url"]
    return [
        ("untrusted", direct(f"{label}-sp-wan", SP), lambda r: not_backend(r, 403)),
        ("untrusted", direct(f"{label}-spa-wan", SPA, DISCOVERY), lambda r: not_backend(r, 403)),
        ("excluded", direct(f"{label}-sp-gw", SP), lambda r: not_backend(r, 403)),
        # no agent_access: the agent tier is refused, published or not (`publish: false` in the flipped variant)
        ("agent", direct(f"{label}-sp-agent", SP), refused_to_agents(reg)),
        ("agent", direct(f"{label}-spa-agent", SPA, DISCOVERY), refused_to_agents(reg)),
        *sp_tunnel_cases(reg, label),
        ("trusted", direct(f"{label}-sp-lan", SP), lambda r: expect(r, 200, app)),
        ("cluster", direct(f"{label}-spa-cluster", SPA, DISCOVERY), lambda r: expect(r, 200, idp)),
        ("trusted", direct(f"{label}-spa-master", SPA, "/realms/master/.well-known/openid-configuration"),
         lambda r: not_backend(r, 404)),
        ("trusted", direct(f"{label}-sp-health", SP, "/healthz"), lambda r: not_backend(r, 404)),
    ]


def variant_forced(reg):
    """The emergency switch: edge_default direct, overridden by force_tunnel."""
    r = copy.deepcopy(reg)
    r["edge_default"], r["force_tunnel"] = "direct", True
    errors = render.validate(r)
    if errors:
        raise RuntimeError(f"forced variant invalid: {errors}")
    return r


def variant_flipped(reg):
    """Both specpulse.ai names in the other publication state, still pinned to the tunnel. Before phase 4's flip that
    is the flip (published); once the flip is committed it is the flip's rollback (unpublished), which must bring
    back the tunnel listener's 404s. So both states are tested whichever is committed."""
    r = copy.deepcopy(reg)
    published = render.published(reg, "specpulse-ai")
    for hid in ("specpulse-ai", "specpulse-ai-auth"):
        r["hosts"][hid]["publish"] = not published
    errors = render.validate(r)
    if errors:
        raise RuntimeError(f"flipped variant invalid: {errors}")
    return r


def suite_forced(reg):
    be = lambda n: reg["hosts"][n]["backend"]["url"]  # noqa: E731
    return [
        ("untrusted", direct("f-router-wan", "router.chifor.me"), lambda r: expect(r, 403)),
        ("tunnel", tunnel("f-router-tun", "router.chifor.me"), lambda r: expect(r, 200, be("router"))),
        *suite_specpulse_pinned(reg, "f"),
    ]


def run_suite(fx, label, suite, groups=()):
    """Run each case from its source; then each group check, (name, check over {id: result})."""
    by_source = {}
    for src, case, chk in suite:
        by_source.setdefault(src, []).append((case, chk))
    failures, every = [], {}
    for src, items in by_source.items():
        results = fx.request(src, [c for c, _ in items])
        got = {r["id"]: r for r in results}
        every.update(got)
        for case, chk in items:
            res = got.get(case["id"], {"error": "no result"})
            errs = chk(res)
            print(f"  {'ok  ' if not errs else 'FAIL'} [{label}] {src:9s} {case['id']}" +
                  ("" if not errs else f": {'; '.join(errs)}"))
            if errs:
                failures.append(case["id"])
    for name, chk in groups:
        errs = chk(every)
        print(f"  {'ok  ' if not errs else 'FAIL'} [{label}] {name}" + ("" if not errs else f": {'; '.join(errs)}"))
        if errs:
            failures.append(name)
    return failures


def specpulse_groups():
    """Identical sign-in callbacks, and identical token requests, each reached the backend (suite_specpulse_repeats)."""
    return [("every identical callback reached the app", lambda got: distinct_answers(got, [f"sp-repeat-{i}" for i in range(3)])),
            ("every identical token request reached Keycloak",
             lambda got: distinct_answers(got, [f"spa-repeat-{i}" for i in range(3)])),
            ("every identical GET reached the app", lambda got: distinct_answers(got, [f"sp-repeat-get-{i}" for i in range(3)]))]


def suite_specpulse_repeats(reg):
    """The same callback three times, the same token request three times, the same GET three times: no answer may
    come from anywhere but the backend."""
    app, idp = reg["hosts"]["specpulse-ai"]["backend"]["url"], reg["hosts"]["specpulse-ai-auth"]["backend"]["url"]
    T = CLIENT_IP["trusted"]
    cases = [("trusted", signin_post(f"sp-repeat-{i}", SP), lambda r: signin_kept(r, app, SP, T)) for i in range(3)]
    cases += [("trusted", signin_post(f"spa-repeat-{i}", SPA, "/realms/sp-login/protocol/openid-connect/token"),
               lambda r: signin_kept(r, idp, SPA, T)) for i in range(3)]
    cases += [("trusted", direct(f"sp-repeat-get-{i}", SP, "/auth/ready?state=same&code=same"),
               lambda r: cached(r, SP, backend=app)) for i in range(3)]
    return cases


def tunnel_logged(text, host, path):
    """Some access-log entry is a plain-HTTP request (the tunnel listener's: the direct one is TLS) to `host` and
    `path`, its query redacted (Caddy's JSON log, one entry per line)."""
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        request = entry.get("request") or {}
        if (str(entry.get("logger", "")).startswith("http.log.access") and request.get("host") == host
                and "tls" not in request and request.get("uri") == path + "?REDACTED"):
            return True
    return False


def handled_logged(text, host, status=503, original=502, cause=None, target=None):
    """The filtered access log has the original failure and final response for `host` (Caddy's JSON log, one entry per line)."""
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (str(entry.get("logger", "")).startswith("http.log.access") and entry.get("status") == status
                and entry.get("upstream_error") == original and (entry.get("request") or {}).get("host") == host
                and entry.get("upstream_cause") in {"dns", "refused", "timeout", "disconnected", "tls", "no_upstreams", "other"}
                and (not cause or entry.get("upstream_cause") == cause)
                and (not target or entry.get("upstream_target") == target)):
            return True
    return False


def check(label, ok, detail=""):
    print(f"  {'ok  ' if ok else 'FAIL'} [{label}]" + (f" {detail}" if detail else ""))
    return [] if ok else [label]


def served_fingerprint(sni="router.chifor.me"):
    """The SHA-256 of the certificate the proxy serves for `sni`, lowercase hex as Fixture.fingerprint() writes it
    ("" when no handshake)."""
    r = docker("run", "--rm", *labels(), "--network", f"{P}-trusted", "--entrypoint", "sh", probe_image(), "-c",
               f"echo | openssl s_client -connect {PROXY_IP['trusted']}:{listener_port(sni)} -servername {sni} 2>/dev/null "
               "| openssl x509 -noout -fingerprint -sha256", check=False)
    out = r.stdout.strip()
    return out.split("=", 1)[1].replace(":", "").lower() if "=" in out else ""


def reloader_metrics(fx):
    p = fx.work / "config" / "reloader" / "metrics"
    return p.read_text() if p.exists() else ""


def scrape(fx, path, metric):
    """GET :9180<path> as Prometheus would: 200, the text exposition Content-Type, the metric."""
    r = fx.request("trusted", [{"id": "scrape", "port": 9180, "host": "x", "target": path}])
    if not r:
        return False, "no response"
    ctypes = r[0].get("headers", {}).get("content-type", [])
    ok = (r[0].get("status") == 200 and ctypes == [render.PROM_TEXT]
          and metric in (r[0].get("body") or ""))
    return ok, f"status {r[0].get('status')}, content-type {ctypes!r}"


def wait_for(pred, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(1)
    return False


def check_probe(fx):
    """The cert-probe sidecar reads the certificate Caddy SERVES for each name daemonset.yaml lists (run here
    in the proxy's network namespace, as in the pod) and reports its expiry per name; the fixture
    certificates live 2 days. A name the served certificate does not cover is a failed probe."""
    snis = probe_snis()
    docker("run", "-d", *labels(), *user_args(), "--name", f"{P}-probe", "--network", f"container:{P}-proxy",
           "-e", "PROBE_INTERVAL=2", "-e", f"PROBE_SNIS={' '.join(snis)}",
           "-v", f"{PROBE}:/probe.sh:ro", "-v", f"{fx.work / 'config'}:/config",
           "--entrypoint", "sh", probe_image(), "/probe.sh")
    path = fx.work / "config" / "reloader" / "probe"
    text = lambda: path.read_text() if path.exists() else ""  # noqa: E731
    failures = []
    for entry in snis:
        sni, _, port = entry.partition(":")  # `<name>:<port>` probes another listener than the direct one
        if int(port or DIRECT_PORT) != listener_port(sni):
            failures += check(f"cert-probe probes {sni} on the listener its LAN record leads to", False, entry)
        ok = wait_for(lambda: f'edge_cert_probe_success{{sni="{sni}"}} 1' in text(), 30)
        detail = ""
        if ok:
            line = [ln for ln in text().splitlines()
                    if ln.startswith(f'edge_cert_served_not_after_seconds{{sni="{sni}"}} ')]
            left = int(line[0].split()[1]) - int(time.time()) if line else -1
            ok = 86400 < left < 3 * 86400
            detail = f"served certificate expires in {left} s"
        failures += check(f"cert-probe reads the expiry of the certificate served for {sni}", ok, detail)
    # the exposition format: each family's samples together, after its TYPE line
    families = [ln.split()[2] for ln in text().splitlines() if ln.startswith("# TYPE ")]
    failures += check("cert-probe groups each metric family once", len(families) == len(set(families)), str(families))
    return failures + check("/probe-metrics scrapes like Prometheus",
                            *scrape(fx, "/probe-metrics", "edge_cert_probe_success"))


def check_probe_refuses_an_uncovered_name(fx):
    """A probe for a name the served certificate does not cover (here: one no site serves, so the default
    pair answers) reports 0 and no expiry, never the other certificate's."""
    (fx.work / "probe-x").mkdir(exist_ok=True)
    docker("run", "-d", *labels(), *user_args(), "--name", f"{P}-probe-x", "--network", f"container:{P}-proxy",
           "-e", "PROBE_INTERVAL=2", "-e", "PROBE_SNIS=probe-uncovered.example", "-v", f"{PROBE}:/probe.sh:ro",
           "-v", f"{fx.work / 'probe-x'}:/config", "--entrypoint", "sh", probe_image(), "/probe.sh")
    path = fx.work / "probe-x" / "reloader" / "probe"
    ok = wait_for(lambda: path.exists() and 'edge_cert_probe_success{sni="probe-uncovered.example"} 0' in path.read_text(), 30)
    ok = ok and "edge_cert_served_not_after_seconds" not in path.read_text()
    docker("rm", "-f", f"{P}-probe-x", check=False)
    return check("cert-probe fails a name the served certificate does not cover", ok)


def renew(fx, cert, tag, mismatched=False):
    """Write a new pair for `cert` into its mounted directory (a mismatched one: a new certificate on the old key);
    returns the new certificate's fingerprint."""
    subdir, _mount, names = fx.zone_certs[cert]
    src = f"{subdir}-{tag}"
    fx.make_cert(src, names[0], sans=names[1:], key_from=subdir if mismatched else None)
    for f in (("tls.crt",) if mismatched else ("tls.key", "tls.crt")):
        shutil.copy(fx.work / src / f, fx.work / subdir / f)
    return fx.fingerprint(src)


def renew_as(fx, cert, tag, cn, sans=()):
    """Write a VALID pair for other names (cn, sans) into `cert`'s mounted directory; returns its fingerprint."""
    subdir = fx.zone_certs[cert][0]
    src = f"{subdir}-{tag}"
    fx.make_cert(src, cn, sans=sans)
    for f in ("tls.key", "tls.crt"):
        shutil.copy(fx.work / src / f, fx.work / subdir / f)
    return fx.fingerprint(src)


def invalid_total(fx):
    m = re.search(r"^edge_cert_invalid_total (\d+)$", reloader_metrics(fx), re.M)
    return int(m.group(1)) if m else -1


def full_pass(fx, seconds=30):
    """True once the reloader has finished a pass that BEGAN after this call: its heartbeat (written after every
    pass, at least RELOAD_INTERVAL apart) has changed twice. The pass under way may have begun before the call, and
    read what the call meant to change; the next one cannot have. An unreadable metrics file is not a change."""
    beats = set()

    def two_more():
        m = re.search(r"^edge_cert_reloader_heartbeat_seconds (\d+)$", reloader_metrics(fx), re.M)
        if m:
            beats.add(m.group(1))
        return len(beats) >= 3

    return wait_for(two_more, seconds)


def settled_invalid(fx, seconds=60):
    """edge_cert_invalid_total once it is unchanged across a full reloader pass (None if it never settles): a pass
    that read a pair before the test changed it counts it late, and a slow mount shows the change late. An unreadable
    counter (-1: the metrics file mid-write) is not a reading, so two of them are not a stable value."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        before = invalid_total(fx)
        if before < 0:
            time.sleep(0.5)
            continue
        if full_pass(fx) and invalid_total(fx) == before:
            return before
    return None


def remove_pair(fx, cert):
    """The Secret deleted, or never created (an optional mount): an empty directory."""
    for f in ("tls.crt", "tls.key"):
        (fx.work / fx.zone_certs[cert][0] / f).unlink(missing_ok=True)


def gauge(fx, cert, value):
    return f'edge_cert_files_not_loaded{{certificate="{cert}"}} {value}' in reloader_metrics(fx)


# a path each host's backend answers 200 for (zone_cases); "/" for every other host
UP_PATHS = {"specpulse-ai": "/login", "specpulse-ai-auth": DISCOVERY}


def zone_cases(reg, cert, label):
    """One request per host of `cert`'s zone, sent to its probe name (a wildcard's concrete name): [(case, backend)]."""
    zone = next(z for z, v in reg["zones"].items() if v["certificate"] == cert)
    return [(direct(f"{label}-{h}", render.probe_name(reg, h), UP_PATHS.get(h, "/")), reg["hosts"][h]["backend"]["url"])
            for h in sorted(reg["hosts"]) if render.zone_of(reg, h) == zone]


def check_reloader(fx, reg):
    """The reloader on a fresh proxy. Its first pass loads what it finds (a renewal that landed before it started
    included) and activates the other zones; a mismatched or malformed pair is kept out and counted; and every pair
    is judged ALONE: a broken or missing specpulse.ai pair never holds back a *.chifor.me renewal (exact served
    fingerprints), and keeps its last staged copy served; a Caddy restart starts on the staged copies."""
    failures = []
    others = [c for c, _ in cert_pairs() if c != "edge-wildcard"]
    fx.start_proxy(reg, reloader=False)
    failures += check("without the reloader, no other zone's site is active",
                      all(not fx.active(c) for c in others)
                      and served_fingerprint(SP) == CERT_SHA["edge-wildcard"])
    # a renewal that lands BEFORE the reloader starts must still be loaded on its first pass
    early = renew(fx, "edge-wildcard", "early")
    fx.start_reloader()
    failures += check("reloader first pass loads a pair that changed before it started",
                      wait_for(lambda: served_fingerprint() == early))
    failures += check("reloader first pass stages and activates every other zone's pair",
                      wait_for(fx.reloader_settled)
                      and all(served_fingerprint(n) == CERT_SHA[c] for c in others for n in fx.zone_probes[c]))
    failures += check("reloader heartbeat and a loaded gauge per certificate exported",
                      all(gauge(fx, c, 0) for c, _ in cert_pairs())
                      and "edge_cert_reloader_heartbeat_seconds" in reloader_metrics(fx))
    failures += check("/reloader-metrics scrapes like Prometheus",
                      *scrape(fx, "/reloader-metrics", "edge_cert_reloader_heartbeat_seconds"))
    loaded = served_fingerprint()
    # the base pair: a mismatched pair (new cert, old key) is never loaded, counted, flagged not-loaded
    renew(fx, "edge-wildcard", "bad", mismatched=True)
    failures += check("mismatched pair kept out and flagged",
                      wait_for(lambda: gauge(fx, "edge-wildcard", 1) and "edge_cert_invalid_total 0" not in reloader_metrics(fx))
                      and served_fingerprint() == loaded)
    (fx.work / "certs" / "tls.crt").write_text("-----BEGIN CERTIFICATE-----\nnot base64\n-----END CERTIFICATE-----\n")
    time.sleep(4)
    failures += check("malformed pair kept out", served_fingerprint() == loaded)
    # a VALID base pair for another domain: refused like a broken one, the previous wildcard still served for every
    # name (without the check it would load within a pass or two: RELOAD_INTERVAL is 1 here)
    wrong = renew_as(fx, "edge-wildcard", "otherdomain", "*.other.example", ("other.example",))
    time.sleep(4)
    failures += check("a valid base pair for another domain is kept out, the previous wildcard served",
                      served_fingerprint() == loaded and served_fingerprint("edge-canary.chifor.me") == loaded
                      and served_fingerprint() != wrong and gauge(fx, "edge-wildcard", 1),
                      f"served {served_fingerprint()[:12]} (want {loaded[:12]}, refused {wrong[:12]})")
    good = renew(fx, "edge-wildcard", "good")
    failures += check("valid renewal served after repair",
                      wait_for(lambda: served_fingerprint() == good) and wait_for(lambda: gauge(fx, "edge-wildcard", 0)))
    for cert in others:
        sans, names = fx.zone_certs[cert][2], fx.zone_probes[cert]  # the certificate's names; the names clients send
        kept = served_fingerprint(names[0])
        # 0. a VALID pair for the wrong names (another domain; then one that covers only some of the site's names, or
        #    for a wildcard site one name under the wildcard without the wildcard itself): refused like a broken one,
        #    counted, flagged for it only, and the previous copy still served for each name
        partial = sans[0] if len(sans) > 1 else names[0]
        for tag, cn, extra in (("otherdomain", "other.example", ("auth.other.example",)), ("partial", partial, ())):
            before = invalid_total(fx)
            wrong = renew_as(fx, cert, tag, cn, extra)
            failures += check(f"a {cert} pair valid only for {', '.join((cn, *extra))} is refused, the previous one served",
                              wait_for(lambda: invalid_total(fx) > before and gauge(fx, cert, 1))
                              and gauge(fx, "edge-wildcard", 0)
                              and all(served_fingerprint(n) == kept for n in names)
                              and all(served_fingerprint(n) != wrong for n in names),
                              f"{cert} {served_fingerprint(names[0])[:12]} (want {kept[:12]}, refused {wrong[:12]})")
        # 1. its pair broken (mismatched): kept out, flagged for it only, its staged copy still served
        renew(fx, cert, "bad", mismatched=True)
        failures += check(f"a mismatched {cert} pair is kept out and flagged for {cert} only",
                          wait_for(lambda: gauge(fx, cert, 1) and gauge(fx, "edge-wildcard", 0))
                          and all(served_fingerprint(n) == kept for n in names))
        # 2. ... and a wildcard renewal is served meanwhile: exactly the new wildcard, exactly the kept copy
        w1 = renew(fx, "edge-wildcard", f"while-{cert}-broken")
        failures += check(f"a wildcard renewal is served while the {cert} pair is broken",
                          wait_for(lambda: served_fingerprint() == w1) and wait_for(lambda: gauge(fx, "edge-wildcard", 0))
                          and served_fingerprint("edge-canary.chifor.me") == w1
                          and all(served_fingerprint(n) == kept for n in names) and gauge(fx, cert, 1),
                          f"wildcard {served_fingerprint()[:12]} (want {w1[:12]}), {cert} {served_fingerprint(names[0])[:12]} "
                          f"(want {kept[:12]})")
        # 3. its Secret gone: the same, and the absence is not an invalid pair: the counter stands still over a full pass
        #    before the renewal is written, and over another once it is served. In between it may rise, but only by the
        #    passes that say they refused the wildcard: renew() copies two files, and a pass that reads between them
        #    rightly counts the half-written pair (in the pod the volume swaps both at once)
        remove_pair(fx, cert)
        settled = settled_invalid(fx)  # not a fixed wait: a pass that read the broken pair may still count it
        refused = fx.reloader_said("the base pair ")
        w2 = renew(fx, "edge-wildcard", f"while-{cert}-missing")
        served = wait_for(lambda: served_fingerprint() == w2) and wait_for(lambda: gauge(fx, "edge-wildcard", 0))
        invalid = invalid_total(fx)
        later = invalid_total(fx) if full_pass(fx) else None
        refused = fx.reloader_said("the base pair ") - refused
        failures += check(f"a wildcard renewal is served while the {cert} pair is missing",
                          settled is not None and served
                          and all(served_fingerprint(n) == kept for n in names) and gauge(fx, cert, 1)
                          and invalid - settled == refused and later == invalid,
                          f"invalid {settled} before the renewal, {invalid} after it and {later} a full pass later, the "
                          f"wildcard refused {refused} times, {served_fingerprint()[:12]} served (want {w2[:12]})")
        # 4. Caddy restarts (a liveness kill: the pod's emptyDirs survive) with the Secret still missing: it starts
        #    on the staged copy, the site active, and the wildcard as mounted
        docker("restart", "-t", "2", f"{P}-proxy")
        fx.wait_up()
        failures += check(f"a Caddy restart serves the staged {cert} copy while its Secret is missing",
                          served_fingerprint() == w2 and all(served_fingerprint(n) == kept for n in names))
        fx.start_reloader()
        # 5. repaired: the renewal is staged and served for each of its names, the wildcard unchanged
        fresh = renew(fx, cert, "good")
        failures += check(f"a {cert} renewal is served for each of its names, the wildcard unchanged",
                          wait_for(lambda: all(served_fingerprint(n) == fresh for n in names))
                          and wait_for(lambda: gauge(fx, cert, 0)) and served_fingerprint() == w2)
        CERT_SHA[cert] = fresh
    CERT_SHA["edge-wildcard"] = served_fingerprint()
    return failures


def check_cold_start(fx, reg):
    """A pod that starts before another zone's first issuance (its optional Secret absent): *.chifor.me is served
    on its own pair, the other zone's names get the catch-all's pair and a 404, a wildcard renewal is served, and
    the zone's site comes up by itself once its Secret appears."""
    failures = []
    for cert, _ in cert_pairs():
        if cert == "edge-wildcard":
            continue
        names = fx.zone_probes[cert]
        remove_pair(fx, cert)
        try:
            fx.start_proxy(reg)  # waits for the base pair only: this zone's is not mounted
        except RuntimeError as e:
            failures += check(f"cold start without the {cert} Secret: the reloader loads the base pair", False,
                              str(e)[-300:])
            continue
        wild = served_fingerprint()
        failures += check(f"cold start without the {cert} Secret: *.chifor.me served on its own pair",
                          wild == fx.fingerprint("certs") and served_fingerprint("edge-canary.chifor.me") == wild)
        cases = zone_cases(reg, cert, f"cold-{cert}")
        got = {r["id"]: r for r in fx.request("trusted", [direct(f"cold-{cert}-router", "router.chifor.me")]
                                               + [c for c, _ in cases])}
        failures += check(f"cold start without the {cert} Secret: chifor.me answered, the zone's names refused",
                          not expect(got.get(f"cold-{cert}-router", {}), 200, reg["hosts"]["router"]["backend"]["url"])
                          and all(not not_backend(got.get(c["id"], {}), 404) for c, _ in cases)
                          and all(served_fingerprint(n) == wild for n in names) and not fx.active(cert)
                          and gauge(fx, cert, 1) and gauge(fx, "edge-wildcard", 0)
                          and "edge_cert_invalid_total 0\n" in reloader_metrics(fx),
                          json.dumps({k: v.get("status") for k, v in got.items()}))
        w = renew(fx, "edge-wildcard", f"cold-{cert}")
        failures += check(f"cold start without the {cert} Secret: a wildcard renewal is served",
                          wait_for(lambda: served_fingerprint() == w) and wait_for(lambda: gauge(fx, "edge-wildcard", 0)))
        first = renew(fx, cert, "first-issuance")
        up = zone_cases(reg, cert, f"up-{cert}")
        failures += check(f"the {cert} Secret appears: its site comes up on its own pair",
                          wait_for(lambda: fx.active(cert) and all(served_fingerprint(n) == first for n in names), 30)
                          and wait_for(lambda: gauge(fx, cert, 0)) and served_fingerprint() == w
                          and all(not expect(r, 200, be) for r, (_, be) in
                                  zip(fx.request("trusted", [c for c, _ in up]), up)))
        CERT_SHA[cert], CERT_SHA["edge-wildcard"] = first, w
    return failures


def main() -> int:
    if shutil.which("docker") is None:
        print("edge_runtime: docker is required", file=sys.stderr)
        return 2

    def _terminate(signum, _frame):  # a cancelled CI job: let `finally` clean up this run
        raise SystemExit(128 + signum)
    for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if sig is not None:
            signal.signal(sig, _terminate)

    probe_image()  # a missing or unpinned cert-probe image fails here, before any container starts
    reg = render.load()
    NO_STORE_HOSTS.update(render.fqdn(reg, h) for h, v in reg["hosts"].items() if v["backend"].get("no_store"))
    NO_TRANSFORM_HOSTS.update(render.fqdn(reg, h) for h, v in reg["hosts"].items()
                              if v["backend"].get("keep_no_transform"))
    work = pathlib.Path(tempfile.mkdtemp(prefix=f"{P}-"))
    fx = Fixture(work, reg)
    failures = []
    try:
        fx.up()
        print(f"edge runtime fixture {RUN}: registry as committed")
        fx.start_proxy(reg)
        failures += run_suite(fx, "committed", suite_committed(reg))
        failures += run_suite(fx, "sandbox", suite_sandbox(reg))
        failures += run_suite(fx, "specpulse", suite_specpulse(reg))
        failures += run_suite(fx, "specpulse", suite_specpulse_repeats(reg), specpulse_groups())
        if render.published(reg, "specpulse-ai"):  # after the flip; before it, the flipped variant below
            failures += check_sp_tunnel_logs(fx, reg)
            failures += availability(fx, reg)
        print("edge runtime fixture: edge_default direct, a private host, vault /admin private")
        fx.start_proxy(variant_direct(reg))
        failures += run_suite(fx, "direct", suite_direct(variant_direct(reg)))
        print("edge runtime fixture: edge_default direct under force_tunnel")
        fx.start_proxy(variant_forced(reg))
        failures += run_suite(fx, "forced", suite_forced(variant_forced(reg)))
        flipped = variant_flipped(reg)
        print("edge runtime fixture: specpulse.ai and auth.specpulse.ai " + (
            "published (phase 4 ahead of its flip)" if render.published(flipped, "specpulse-ai")
            else "unpublished again (the flip's rollback)"))
        fx.start_proxy(flipped)
        failures += run_suite(fx, "flipped", suite_specpulse(flipped) + suite_specpulse_pinned(flipped, "p"))
        if render.published(flipped, "specpulse-ai"):
            failures += check_sp_tunnel_logs(fx, flipped)
            failures += availability(fx, flipped)
        print("edge runtime fixture: failures (auth service and upstreams down) and log redaction")
        fx.start_proxy(reg)
        docker("stop", f"{P}-auth")
        docker("stop", f"{P}-echo")
        retry = direct("restart", SP, "/login", headers=BROWSER)
        failures += run_suite(fx, "fail", failure_cases() + [
            ("trusted", retry, lambda r: unavailable(r, SP, True, refresh=True)),
            # the router down: the edge's own 502 on an App host carries the policy (rule 12)
            ("trusted", direct("apps-502", APPS), lambda r: own_error(r, 502))])
        docker("start", f"{P}-echo")
        time.sleep(1)
        failures += run_suite(fx, "logs", sentinel_cases(reg) + [
            ("trusted", retry, lambda r: expect(r, 200, reg["hosts"][APP_KEY]["backend"]["url"]))])
        text = fx.logs()
        failures += check("the echo's reply sentinels are the fixture's",
                          all(s in (SUPPORT / "servers.py").read_text(encoding="utf-8") for s in REPLY_SENTINELS))
        leaked = [s for s in SENTINELS + SIGNIN_SENTINELS + REPLY_SENTINELS if s in text]
        failures += check("no credential, query or sign-in sentinel in the access or error log", not leaked,
                          f"leaked {leaked}" if leaked else "")
        failures += check("the access log was exercised with the sign-in callback", '"uri":"/auth/callback"' in text)
        failures += check_share_logs(text)

        failures += check("forward auth and unrelated proxy failures remain visible as 502",
                          handled_logged(text, "dsh.chifor.me", 502, target="auth:9091")
                          and handled_logged(text, "router.chifor.me", 502, target="echo:8080"))
        failures += check("an App host's upstream failure is logged with its cause and target, as answered",
                          handled_logged(text, APPS, 502, target="echo:8080"))
        failures += check("both hosts logged their handled callbacks",
                          all(handled_logged(text, host) for host in (SP, SPA)))
        failures += check_probe(fx)
        failures += check_probe_refuses_an_uncovered_name(fx)
        failures += check_reloader(fx, reg)
        failures += check_cold_start(fx, reg)
    finally:
        try:
            if failures:
                print(fx.logs()[-4000:])
                print(f"the certificate reloader said:\n{fx.reloader_log()}")
        finally:  # whatever became of the logs: nothing of this run stays behind
            try:
                fx.down()
            finally:
                shutil.rmtree(work, ignore_errors=True)
    print(f"edge runtime fixture: {'FAILED ' + str(len(failures)) if failures else 'all passed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
