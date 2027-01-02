"""Backends for the edge runtime fixture (scripts/tests/edge_runtime.py), run inside python:alpine.

    python servers.py echo        # :8080 HTTP  - answers every request with what it received, as JSON
    python servers.py echo-tls    # :8443 HTTPS - the same, plus the SNI the proxy sent (/certs/echo.*)
    python servers.py auth        # :9091 HTTP  - a stand-in for Authelia's forward-auth endpoint

The echo body is {"method", "target", "sni", "headers": [[name, value], ...], "body"} so the harness
can assert exactly which headers, request body (and which TLS server name) reached a backend;
X-Test-Backend names the upstream the proxy chose. `X-Test-Reply: oauth` makes the echo answer 303
with a Location and a Set-Cookie carrying fixed sentinels (REPLY_SENTINELS), the shape of a sign-in
callback's answer, so the harness can assert they reach the client and never the proxy's logs.
`X-Test-Reply: no-store` / `no-transform` / `cacheable` / `cacheable-no-transform` answer with that Cache-Control, and every answer carries
X-Test-Seq, a per-server counter, so two identical requests are seen to reach the backend twice.
`X-Test-Reply: clear-site-data` answers 200 with a Clear-Site-Data (CLEAR_SITE_DATA), which an App host must never
pass to the browser. `X-Test-Reply: csp` answers 200 with a Content-Security-Policy of its own (OWN_POLICY, the shape
of sandbox-router's), and `weak-csp` with one that allows workers (WEAK_POLICY): an App host passes either unchanged,
with worker-src 'none' beside it as a field of its own. The harness imports both from here.
`X-Test-Reply: upgrade` answers 101 Switching Protocols (Upgrade: websocket) with the same Set-Cookie and
Clear-Site-Data and X-Test-Cookie naming whether a Cookie header arrived, then closes: a 101 has no echo body, so the
harness reads what reached the backend from that header.

The auth stand-in answers by the request's `X-Test-Auth` header:
  allow -> 200 with Remote-* identity headers. Remote-Name carries what the auth service itself
           received (CF-Connecting-IP, X-Forwarded-For/Proto/Host), so the harness can assert the
           proxy's headers TOWARD Authelia through the backend's echo.
  deny  -> 403, as Authelia answers an authenticated user outside the rule's group.
  else  -> 302 to the portal, as Authelia answers an anonymous browser.
"""
import json
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SNI = {}
REPLY_SENTINELS = ["SENTINEL-LOC-4b1d", "SENTINEL-STATE-8e2f", "SENTINEL-SETCOOKIE-6a0c"]
CLEAR_SITE_DATA = '"cookies", "storage"'  # its "cookies" clears every cookie of the registrable domain
OWN_POLICY = "default-src 'none'; script-src 'self'; worker-src 'none'"  # an upstream's own policy
WEAK_POLICY = "script-src 'self'"  # one under which worker-src falls back to script-src: same-origin workers allowed
REPLIES = {**{str(n): (n, []) for n in (502, 503, 504)},
           "oauth": (303, [("Location", f"https://app.example/auth/ready?code={REPLY_SENTINELS[0]}"
                                        f"&state={REPLY_SENTINELS[1]}"),
                           ("Set-Cookie", f"sp_session={REPLY_SENTINELS[2]}; Path=/; Secure; HttpOnly")]),
           "clear-site-data": (200, [("Clear-Site-Data", CLEAR_SITE_DATA)]),
           "csp": (200, [("Content-Security-Policy", OWN_POLICY)]),
           "weak-csp": (200, [("Content-Security-Policy", WEAK_POLICY)]),
           # an upstream's own cache policy: the proxy must pass it unchanged
           "no-store": (200, [("Cache-Control", "no-store")]),
           "no-transform": (200, [("Cache-Control", "no-store, no-transform")]),
           "cacheable-no-transform": (200, [("Cache-Control", "No-Transform, public, max-age=3600")]),
           "cacheable": (200, [("Cache-Control", "public, max-age=3600")])}
SEQ = [0]  # every answer carries X-Test-Seq, one more each time: two answers alike were two requests


class Echo(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        received = self.rfile.read(length) if length else b""
        sni = SNI.get(id(self.connection))
        body = json.dumps({"method": self.command, "target": self.path, "sni": sni,
                           "headers": [[k, v] for k, v in self.headers.items()],
                           "body": received.decode(errors="replace")}).encode()
        reply = self.headers.get("X-Test-Reply")
        if reply == "reset":
            self.close_connection = True
            return
        if reply == "upgrade":
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Set-Cookie", f"sp_session={REPLY_SENTINELS[2]}; Path=/; Secure; HttpOnly")
            self.send_header("Clear-Site-Data", CLEAR_SITE_DATA)
            self.send_header("X-Test-Cookie", "present" if "Cookie" in self.headers else "absent")
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            return
        if reply == "interrupt":
            self.send_response(200)
            self.send_header("Content-Length", "65536")
            self.end_headers()
            self.wfile.write(b"x" * 32768)
            self.wfile.flush()
            self.close_connection = True
            return
        status, extra = REPLIES.get(reply, (200, []))
        SEQ[0] += 1
        self.send_response(status)
        for k, v in extra:
            self.send_header(k, v)
        self.send_header("X-Test-Seq", str(SEQ[0]))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = _answer

    def log_message(self, *args):
        pass


class Auth(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self):
        verdict = self.headers.get("X-Test-Auth")
        if verdict == "allow":
            seen = {k.lower(): v for k, v in self.headers.items()}
            self.send_response(200)
            self.send_header("Remote-User", "alice")
            self.send_header("Remote-Groups", "admins")
            self.send_header("Remote-Email", "alice@example.test")
            self.send_header("Remote-Name", "cf={};xff={};proto={};host={}".format(
                seen.get("cf-connecting-ip", ""), seen.get("x-forwarded-for", ""),
                seen.get("x-forwarded-proto", ""), seen.get("x-forwarded-host", "")))
            # The proxy must not copy anything else from the auth answer.
            self.send_header("Remote-Extra", "must-not-be-copied")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if verdict == "deny":
            body = b"forbidden by the auth stand-in"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(302)
        self.send_header("Location", "https://sso.chifor.me/?rd=anonymous")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = do_HEAD = _answer

    def log_message(self, *args):
        pass


class TLSServer(ThreadingHTTPServer):
    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("/certs/echo.crt", "/certs/echo.key")

        def remember(sslsock, name, _ctx):
            SNI[id(sslsock)] = name
        ctx.sni_callback = remember
        self.socket = ctx.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)

    def get_request(self):
        sock, addr = self.socket.accept()
        sock.do_handshake()
        # the handler sees the same SSLSocket object the callback recorded
        return sock, addr


if __name__ == "__main__":
    kind = sys.argv[1]
    if kind == "echo":
        ThreadingHTTPServer(("0.0.0.0", 8080), Echo).serve_forever()
    elif kind == "echo-tls":
        TLSServer(("0.0.0.0", 8443), Echo).serve_forever()
    else:
        ThreadingHTTPServer(("0.0.0.0", 9091), Auth).serve_forever()
