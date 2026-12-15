"""Runs `rclone authorize drive <blob> --auth-no-open-browser` for scripts/specpulse-readback-auth.sh, bounded at 15 minutes.

rclone's stdout (the paste block, which holds the token) is inherited: it goes straight to this process's stdout, the pipe
into the network-less build container, and is never read here. rclone's stderr is read here and NOT forwarded: only the
sign-in link (http://127.0.0.1:53682/auth?state=..., the one thing the owner needs) is printed, once, to stderr, and on failure a
fixed code with the known causes that appeared. Nothing else rclone logs reaches the terminal.

rclone binds its fixed redirect listener to the container's 127.0.0.1:53682, which Docker cannot publish, so a forwarder here
listens on 53683 (published by the caller on the HOST's 127.0.0.1:53682 only) and relays each connection, unread, to it."""
import re
import socket
import subprocess
import sys
import threading

CMD = ["timeout", "900", "rclone", "authorize", "drive"]
LISTEN, TARGET = ("0.0.0.0", 53683), ("127.0.0.1", 53682)
LINK = re.compile(r"http://127\.0\.0\.1:53682/auth\?state=[A-Za-z0-9_-]+")
CAUSES = (("access_denied", "access_denied"), ("invalid_client", "invalid_client"), ("invalid_scope", "invalid_scope"),
          ("redirect_uri_mismatch", "redirect_uri_mismatch"), ("address already in use", "port-in-use"))


def say(text):
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def _pump(src, dst):
    try:
        while True:
            b = src.recv(65536)
            if not b:
                break
            dst.sendall(b)
    except OSError:
        pass
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def _relay(conn, target):
    with conn:
        try:
            up = socket.create_connection(target, timeout=10)
        except OSError:
            return  # rclone is not listening (yet, or any more): the browser sees a closed connection
        with up:
            up.settimeout(None)
            back = threading.Thread(target=_pump, args=(up, conn), daemon=True)
            back.start()
            _pump(conn, up)
            back.join(30)


def forward(listen=LISTEN, target=TARGET):
    """Starts the forwarder; returns the listening socket. Connections are relayed byte for byte, never parsed or logged."""
    srv = socket.create_server(listen)

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=_relay, args=(c, target), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    return srv


def run(blob):
    if not re.fullmatch(r"[A-Za-z0-9+/]+", blob or ""):
        say("FAIL authorize-bad-blob")
        return 1
    if LISTEN:
        try:
            forward()
        except OSError as e:
            say("FAIL authorize-forwarder (%s)" % type(e).__name__)
            return 1
    p = subprocess.Popen(CMD + [blob, "--auth-no-open-browser"], stdout=None, stderr=subprocess.PIPE, text=True,
                         errors="replace")
    shown, seen = False, set()
    for line in p.stderr:
        m = LINK.search(line)
        if m and not shown:
            say("Sign-in link (open it in a browser on this machine): " + m.group(0))
            shown = True
        seen.update(name for pattern, name in CAUSES if pattern in line)
    rc = p.wait()
    if rc == 0:
        say("PASS authorize-completed")
        return 0
    if rc == 124 or rc == 143:
        seen.add("timed-out")
    say("FAIL authorize-failed (rclone exit %d; %s)" % (rc, ", ".join(sorted(seen)) or "unrecognised"))
    return 1


if __name__ == "__main__":
    sys.exit(run(sys.argv[1] if len(sys.argv) == 2 else ""))
