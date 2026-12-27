#!/usr/bin/env python3
"""Smoke-test every registry host through the edge VIP, as a client on the LAN would reach it.

    python3 scripts/edge/smoke.py                      # from a trusted LAN host
    python3 scripts/edge/smoke.py --as untrusted       # from a source outside the trusted ranges
    python3 scripts/edge/smoke.py --as automation      # from a lab static that is in the LAN tier, not the admin tier
    python3 scripts/edge/smoke.py --as agent           # from an agent-tier source (a Proxmox host, an agent VM)
    python3 scripts/edge/smoke.py --host router --host id
    python3 scripts/edge/smoke.py --as agent --emit-sh > smoke.sh   # the checks as a curl script, for a machine without this repository

Each host gets an anonymous `GET` over TLS to the VIP with SNI and Host set to its name, like
`curl --resolve <name>:443:<vip>`, for each outcome its registry `smoke` lists (one, or a list, each
for its `path`, default /). A wildcard host is probed by one concrete name under it, edge-smoke in place
of the `*` (render.probe_name). The certificate must verify against the system trust store and cover
the name. The answer must match the outcome (status, optional Location fragment). Paths and Locations are
printed without their query and fragment. `--as untrusted`
instead expects 403 for every host that is not direct, and the normal outcome for direct ones: run
it from a pod or another non-trusted source. `--as automation` expects 403 for the admin surfaces (private
hosts, Access-gated hosts in tunnel mode) and the normal outcome elsewhere. `--as agent` expects the normal
outcome on the `agent_access` hosts and on direct ones, and 403 for every other host (`expected()` below).

`--emit-sh` opens no connection. It prints a POSIX sh script (curl only) that makes the same requests and
compares the status and the Location, for a machine that has neither this repository nor PyYAML: a Proxmox
host. The script carries host names, paths and expected statuses from the registry, and no credential. Its curl
reads no curlrc and uses no proxy, so the request leaves from that machine and goes to the VIP.
Stdlib only, plus PyYAML through render.load.
"""
from __future__ import annotations

import argparse
import http.client
import ipaddress
import pathlib
import shlex
import socket
import ssl
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import render  # noqa: E402


class PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to a fixed address with SNI and certificate checks for `server_name`."""

    def __init__(self, address, server_name, port=443, timeout=15, context=None):
        super().__init__(server_name, port, timeout=timeout, context=context)
        self._address = address
        self._server_name = server_name

    def connect(self):
        sock = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self._server_name)
        # read now: getresponse() drops the socket when the server closes the connection
        self.peer_cert = self.sock.getpeercert()


def shown(url: str) -> str:
    """A path or URL as printed: without its query and fragment, which can carry a sign-in's code, state or token
    (the assertions use the whole value; only what reaches an operator's terminal or a CI log is cut)."""
    cut = min((i for i in (url.find("?"), url.find("#")) if i >= 0), default=-1)
    return url if cut < 0 else url[:cut] + "?…"


def check(vip, fqdn, expect, insecure=False, path="/"):
    ctx = ssl.create_default_context()
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    conn = PinnedHTTPS(vip, fqdn, context=ctx)
    t0 = time.monotonic()
    try:
        # A browser's Accept: Authelia answers a client that sends none with 401 instead of the
        # 302 to its login page that the registry's smoke outcomes describe.
        conn.request("GET", path, headers={"User-Agent": "edge-smoke/1",
                                           "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        resp = conn.getresponse()
        resp.read(4096)
        cert = getattr(conn, "peer_cert", None) if not insecure else None
    except (OSError, ssl.SSLError, http.client.HTTPException) as e:
        return False, f"{type(e).__name__}: {e}"
    finally:
        conn.close()
    ms = int((time.monotonic() - t0) * 1000)
    problems = []
    if "status" in expect and resp.status != expect["status"]:
        problems.append(f"status {resp.status} != {expect['status']}")
    if "status_any" in expect and resp.status not in expect["status_any"]:
        problems.append(f"status {resp.status} not in {expect['status_any']}")
    loc = resp.getheader("Location") or ""
    if expect.get("location_contains") and expect["location_contains"] not in loc:
        problems.append(f"Location {shown(loc)!r} lacks {shown(expect['location_contains'])!r}")
    if cert:
        days = (ssl.cert_time_to_seconds(cert["notAfter"]) - time.time()) / 86400
        if days < 14:
            problems.append(f"certificate expires in {days:.0f} days")
    detail = f"{resp.status} {ms}ms" + (f" -> {shown(loc)[:60]}" if loc else "")
    return not problems, detail + ("" if not problems else "  [" + "; ".join(problems) + "]")


ROLES = ["trusted", "automation", "agent", "untrusted"]


def expected(reg, name, role, expect):
    """The outcome `role` must get for one smoke entry of host `name` on the direct listener (render._host_body,
    step 1): a direct-mode host serves every source; a private host and an Access-gated tunnel-mode host serve the
    admin tier only; any other tunnel-mode host serves the LAN tier, and the agent tier when it has agent_access.
    It knows hosts, not paths: no smoke entry asks for a restricted path (SmokeRoles in test_edge_render.py)."""
    h = reg["hosts"][name]
    mode = render.effective_mode(reg, name)
    if mode == "direct" or role == "trusted":
        return expect
    admin_only = mode == "private" or h["access_gated"]
    if role == "automation" and not admin_only:
        return expect
    if role == "agent" and not admin_only and h.get("agent_access"):
        return expect
    return {"status": 403}


def emit_sh(reg, names, role, vip) -> str:
    """The same checks as a POSIX sh script for a machine without this repository (curl only; see the docstring)."""
    lines = ["#!/bin/sh", f"# GENERATED by scripts/edge/smoke.py --as {role} --emit-sh; edge smoke via {vip}.",
             "# Anonymous GETs only: no credential is read or sent. Exit 1 when an outcome differs.",
             "fail=0",
             "chk() {  # name path statuses location-fragment",
             # -q has to be the first option: no curlrc. --noproxy: with a proxy, --resolve does not hold.
             "  out=$(curl -q --noproxy '*' -sS -o /dev/null -m 15 -A edge-smoke/1 \\",
             "    -H 'Accept: text/html,application/xhtml+xml,*/*;q=0.8' \\",
             f"    --resolve \"$1:443:{vip}\" -w '%{{http_code}} %{{redirect_url}}' \"https://$1$2\" 2>&1) || out=\"ERR $out\"",
             "  code=${out%% *}; loc=${out#* }",
             "  case \" $3 \" in *\" $code \"*) r=ok ;; *) r=FAIL ;; esac",
             "  if [ -n \"$4\" ]; then case \"$loc\" in *\"$4\"*) ;; *) r=FAIL ;; esac; fi",
             "  [ \"$r\" = ok ] || fail=1",
             "  printf '%-4s %-34s got %s want %s\\n' \"$r\" \"$1${2%%\\?*}\" \"$code\" \"$3\"",
             "}",
             f"echo \"edge smoke via {vip} as {role} from $(hostname) at $(date -u +%Y-%m-%dT%H:%M:%SZ)\""]
    for name in names:
        fqdn = render.probe_name(reg, name)  # a wildcard host's concrete name, as in main(): curl refuses a `*`
        h = reg["hosts"][name]
        for expect in h["smoke"] if isinstance(h["smoke"], list) else [h["smoke"]]:
            path = expect.get("path", "/")
            want = expected(reg, name, role, expect)
            statuses = " ".join(str(x) for x in want.get("status_any", [want.get("status")]))
            lines.append("chk " + " ".join(shlex.quote(x) for x in (fqdn, path, statuses,
                                                                     want.get("location_contains", ""))))
    lines.append("chk " + " ".join(shlex.quote(x) for x in (f"edge-smoke-unknown.{reg['zone']}", "/", "404", "")))
    lines.append("[ \"$fail\" = 0 ] && echo 'all passed' || echo 'FAILED'")
    lines.append("exit \"$fail\"")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--as", dest="role", choices=ROLES, default="trusted")
    ap.add_argument("--emit-sh", action="store_true",
                    help="print the checks as a curl-only sh script instead of running them (no connection)")
    # IPv4 only: the address goes into the emitted script, and the zone of an IPv6 address can hold any text
    ap.add_argument("--vip", type=ipaddress.IPv4Address, help="IPv4 address to connect to (default: the registry's vip)")
    ap.add_argument("--host", action="append", help="only these registry names (repeatable)")
    ap.add_argument("--insecure", action="store_true", help="skip certificate verification")
    args = ap.parse_args(argv)
    reg = render.load()
    vip = str(args.vip or reg["vip"])
    names = sorted(args.host or reg["hosts"])
    unknown = [n for n in names if n not in reg["hosts"]]
    if unknown:
        print(f"not in the registry: {unknown}", file=sys.stderr)
        return 2
    if args.emit_sh:
        # bytes, so a Windows workstation does not turn the newlines into CRLF on the way to `ssh ... sh`
        text = emit_sh(reg, names, args.role, vip)
        out = getattr(sys.stdout, "buffer", None)
        if out is None:
            sys.stdout.write(text)
        else:
            sys.stdout.flush()
            out.write(text.encode("utf-8"))
        return 0
    failed = 0
    for name in names:
        h = reg["hosts"][name]
        fqdn = render.probe_name(reg, name)  # the host's name, or edge-smoke.<rest> for a wildcard
        mode = render.effective_mode(reg, name)
        for expect in h["smoke"] if isinstance(h["smoke"], list) else [h["smoke"]]:
            path = expect.get("path", "/")
            expect = expected(reg, name, args.role, expect)
            ok, detail = check(vip, fqdn, expect, insecure=args.insecure, path=path)
            failed += not ok
            where = fqdn if path == "/" else f"{fqdn}{shown(path)}"
            print(f"{'ok  ' if ok else 'FAIL'} {where:28s} {mode:8s} {detail}")
    # An unknown name must get nothing.
    ok, detail = check(vip, f"edge-smoke-unknown.{reg['zone']}", {"status": 404}, insecure=args.insecure)
    failed += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {'(unknown host)':28s} {'-':8s} {detail}")
    print(f"edge smoke via {vip} as {args.role}: {'all passed' if not failed else f'{failed} FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
