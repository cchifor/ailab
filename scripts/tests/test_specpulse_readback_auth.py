"""The read-back Drive authorization helper (scripts/specpulse-readback-auth.sh, build_conf.py, verify_conf.py): the config is
read-only, independent of the cluster's OAuth client, carries the escrowed crypt values and no usable access token, is
published only once verified, is verified again by every read-back, and nothing secret is printed."""
import base64
import configparser
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "specpulse-readback-auth.sh"
BACKUP = REPO / "scripts" / "specpulse-backup.sh"
HELPER = REPO / "scripts" / "specpulse-readback-auth"


def load(name):
    spec = importlib.util.spec_from_file_location("sp_" + name, HELPER / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = load("verify_conf")
AUTHORIZED = {"access_token": "ya29.dummy-access-token-old", "token_type": "Bearer", "refresh_token": "1//dummy-refresh-token-x",
              "expiry": "2026-12-15T16:00:00Z"}
STORED = {"access_token": V.PLACEHOLDER, "token_type": "Bearer", "refresh_token": AUTHORIZED["refresh_token"], "expiry": V.EXPIRED}
PW, SALT = "p" * 40, "s" * 40
SECRETS = (PW, SALT, AUTHORIZED["access_token"], AUTHORIZED["refresh_token"])


def paste(body):
    return ("2026/12/15 NOTICE: Got code\nPaste the following into your remote machine --->\n%s\n<---End paste\n" % body)


def blob(m):
    return base64.b64encode(json.dumps(m).encode()).decode().rstrip("=")


def conf(token=STORED, gdrive="type = drive\nscope = drive.readonly\n", crypt_remote="gdrive:ailab-backups", extra=""):
    tok = token if isinstance(token, str) else json.dumps(token)
    return ("%s[gdrive]\n%stoken = %s\n\n[gdrive-crypt]\ntype = crypt\nremote = %s\nfilename_encryption = standard\n"
            "directory_name_encryption = true\npassword = OBSCURED-PW-VALUE\npassword2 = OBSCURED-SALT-VALUE\n"
            % (extra, gdrive, tok, crypt_remote))


def captured(fn):
    out, err, code = io.StringIO(), io.StringIO(), None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = fn()
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


class BuildConfTests(unittest.TestCase):
    def setUp(self):
        self.m = load("build_conf")
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp-rbauth-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "out").mkdir()
        self.m.OUT, self.m.FINAL = str(tmp / "out" / "rclone.conf.unverified"), str(tmp / "out" / "rclone.conf")
        self.m.ESCROW = str(tmp / "escrow")
        (tmp / "escrow").write_text("# escrow\ncrypt_password: %s\r\ncrypt_salt = '%s'\n" % (PW, SALT))
        # like rclone's (base64url without padding)
        self.m.obscure = lambda v: "OBSCURED-" + base64.urlsafe_b64encode(v[::-1].encode()).decode().rstrip("=")

    def run_main(self, stdin, fn=None):
        with unittest.mock.patch("sys.stdin", io.StringIO(stdin)):
            return captured(fn or self.m.main)

    def test_the_config_has_rclones_own_client_the_escrowed_crypt_and_only_the_refresh_token(self):
        for form in (blob({"client_id": "", "client_secret": "", "token": json.dumps(AUTHORIZED)}), json.dumps(AUTHORIZED)):
            if os.path.exists(self.m.OUT):
                os.remove(self.m.OUT)
            code, out, _ = self.run_main(paste(form))
            self.assertIsNone(code, out)
            self.assertTrue(out.startswith("PASS readback-conf-written (unverified)"), out)
            self.assertFalse(os.path.exists(self.m.FINAL))  # only the unverified name; the caller publishes after verify
            text = pathlib.Path(self.m.OUT).read_text()
            cp = configparser.ConfigParser(interpolation=None)
            cp.read_string(text)
            self.assertEqual(cp.sections(), ["gdrive", "gdrive-crypt"])
            g, c = dict(cp.items("gdrive")), dict(cp.items("gdrive-crypt"))
            self.assertEqual(set(g), {"type", "scope", "token"})  # no client_id/secret: rclone's built-in client
            self.assertEqual((g["type"], g["scope"]), ("drive", "drive.readonly"))
            self.assertEqual(json.loads(g["token"]), STORED)  # the authorization's access token is not kept
            self.assertNotIn(AUTHORIZED["access_token"], text)
            self.assertEqual(c, {"type": "crypt", "remote": "gdrive:ailab-backups", "filename_encryption": "standard",
                                 "directory_name_encryption": "true", "password": self.m.obscure(PW),
                                 "password2": self.m.obscure(SALT)})
            self.assertIsNone(V.shape(V.parse(text)), "what build writes is what verify accepts")
            if os.name == "posix":
                self.assertEqual(oct(os.stat(self.m.OUT).st_mode & 0o777), "0o600")
            for secret in SECRETS + (self.m.obscure(PW), self.m.obscure(SALT)):
                self.assertNotIn(secret, out)
            for value in (PW, SALT):  # not even a digest of the crypt values
                self.assertNotIn(hashlib.sha256(value.encode()).hexdigest()[:8], out)

    def test_an_existing_config_verified_or_not_is_never_replaced(self):
        for existing in (self.m.FINAL, self.m.OUT):
            pathlib.Path(existing).write_text("keep")
            code, out, _ = self.run_main(paste(json.dumps(AUTHORIZED)))
            self.assertEqual(code, 1)
            self.assertIn("FAIL readback-conf-exists", out)
            self.assertEqual(pathlib.Path(existing).read_text(), "keep")
            os.remove(existing)

    def test_bad_input_refuses_and_writes_nothing(self):
        no_refresh = dict(AUTHORIZED)
        del no_refresh["refresh_token"]
        cases = {
            "no paste block": ("Waiting for code...\n", "authorize-output-has-no-paste-block"),
            "blob without token": (paste(blob({"client_id": ""})), "authorize-blob-has-no-token"),
            "not base64": (paste("!!!not-base64!!!"), "authorize-blob-undecodable"),
            "token without refresh": (paste(json.dumps(no_refresh)), "token-has-no-refresh-token"),
            "refresh not a string": (paste(json.dumps(dict(AUTHORIZED, refresh_token=["x"]))), "token-has-no-refresh-token"),
        }
        for name, (stdin, want) in cases.items():
            code, out, _ = self.run_main(stdin)
            self.assertEqual(code, 1, name)
            self.assertIn("FAIL " + want, out, name)
            self.assertFalse(os.path.exists(self.m.OUT), name)
        for text, want in (("crypt_password: x\n", "escrow-incomplete"),
                           ("crypt_password: x\ncrypt_password: y\ncrypt_salt: z\n", "escrow-duplicate-crypt_password")):
            pathlib.Path(self.m.ESCROW).write_text(text)
            code, out, _ = self.run_main(paste(json.dumps(AUTHORIZED)))
            self.assertIn("FAIL " + want, out)
            self.assertFalse(os.path.exists(self.m.OUT))

    def test_the_crypt_values_reach_rclone_obscure_exactly(self):
        b = load("build_conf")
        seen = []

        def fake_run(argv, input=None, capture_output=None):
            seen.append((argv, input))
            return unittest.mock.Mock(returncode=0, stdout=b"OBSCURED\n")
        with unittest.mock.patch.object(b.subprocess, "run", fake_run):
            self.assertEqual(b.obscure(PW), "OBSCURED")
        self.assertEqual(seen, [(["rclone", "obscure", "-"], PW.encode())])  # on stdin, not argv, and no line end added
        for bad in ("a\nb", "a\rb"):
            code, out, _ = captured(lambda: b.obscure(bad))
            self.assertEqual((code, out.strip()), (1, "FAIL escrow-value-has-a-line-break"))

    @unittest.skipUnless(shutil.which("rclone"), "needs the pinned rclone (run in the helper image)")
    def test_the_obscured_values_reveal_to_the_escrowed_ones_with_the_real_rclone(self):
        b = load("build_conf")
        for v in (PW, SALT, "Zx9-" * 10, "a b'c\"d=e"):  # fake values only: reveal takes its input on argv
            o = b.obscure(v)
            self.assertNotIn(v, o)
            r = subprocess.run(["rclone", "reveal", o], capture_output=True, text=True, timeout=60)
            self.assertEqual((r.returncode, r.stdout), (0, v + "\n"), v)

    def test_an_unexpected_error_prints_only_its_class(self):
        pathlib.Path(self.m.ESCROW).write_bytes(b"crypt_password: \xff" + PW.encode() + b"\n")  # undecodable escrow
        code, out, err = self.run_main(paste(json.dumps(AUTHORIZED)), fn=self.m.cli)
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "FAIL build-error (UnicodeDecodeError)")
        self.assertEqual(err, "")
        self.assertFalse(os.path.exists(self.m.OUT))


FAKE_RCLONE_AUTHORIZE = r'''import os, sys
assert sys.argv[-1] == "--auth-no-open-browser", sys.argv
print("Paste the following into your remote machine --->")
print("eyJ0b2tlbiI6InlhMjkuc2VjcmV0In0")
print("<---End paste")
sys.stdout.flush()
for line in ("NOTICE: Make sure your Redirect URL is set to http://127.0.0.1:53682/ in your custom config.",
             "NOTICE: Please go to the following link: http://127.0.0.1:53682/auth?state=AbC_d-9xyz",
             "NOTICE: Please go to the following link: http://127.0.0.1:53682/auth?state=AbC_d-9xyz",
             "NOTICE: Log in and authorize rclone for access",
             "DEBUG : exchange answered {\"access_token\":\"ya29.leaked-in-a-log\",\"refresh_token\":\"1//leaked\"}"):
    sys.stderr.write(line + "\n")
if os.environ.get("FAKE_DENY"):
    sys.stderr.write("CRITICAL: Failed to get token: oauth2: access_denied\n")
    sys.exit(1)
'''


class AuthorizeTests(unittest.TestCase):
    """authorize.py with a fake `rclone authorize`: the paste block passes through stdout untouched; of rclone's logs only the
    sign-in link reaches stderr."""

    def run_authorize(self, blob, **env):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp-rbauthz-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "fake.py").write_text(FAKE_RCLONE_AUTHORIZE)
        code = ("import importlib.util, sys\n"
                "s = importlib.util.spec_from_file_location('a', %r); m = importlib.util.module_from_spec(s); s.loader.exec_module(m)\n"
                "m.CMD = [sys.executable, %r]\nm.LISTEN = None\nsys.exit(m.run(%r))\n"
                % (str(HELPER / "authorize.py"), str(tmp / "fake.py"), blob))
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=dict(os.environ, **env))

    def test_only_the_link_reaches_the_terminal_and_the_paste_block_passes_through(self):
        r = self.run_authorize("eyJzY29wZSI6ImRyaXZlLnJlYWRvbmx5In0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "Paste the following into your remote machine --->\neyJ0b2tlbiI6InlhMjkuc2VjcmV0In0\n"
                                   "<---End paste\n")
        self.assertEqual(r.stderr.splitlines(), [
            "Sign-in link (open it in a browser on this machine): http://127.0.0.1:53682/auth?state=AbC_d-9xyz",
            "PASS authorize-completed"])

    def test_a_refusal_is_a_fixed_code_and_a_bad_blob_runs_nothing(self):
        r = self.run_authorize("eyJzY29wZSI6ImRyaXZlLnJlYWRvbmx5In0", FAKE_DENY="1")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.splitlines()[-1], "FAIL authorize-failed (rclone exit 1; access_denied)")
        self.assertNotIn("leaked", r.stderr)
        r = self.run_authorize("a b; touch /tmp/x")
        self.assertEqual((r.returncode, r.stdout, r.stderr.strip()), (1, "", "FAIL authorize-bad-blob"))

    def test_the_forwarder_relays_each_connection_byte_for_byte(self):
        import socket
        import threading
        a = load("authorize")
        target = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(target.close)
        got = []

        def callback_server():  # stands in for rclone's listener: reads a request, answers, closes
            for _ in range(2):
                c, _ = target.accept()
                with c:
                    buf = b""
                    while not buf.endswith(b"\r\n\r\n"):
                        chunk = c.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    got.append(buf)
                    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\nsuccess" + bytes(range(256)))
        threading.Thread(target=callback_server, daemon=True).start()
        srv = a.forward(("127.0.0.1", 0), target.getsockname())
        self.addCleanup(srv.close)
        for path in (b"/auth?state=AbC", b"/?state=AbC&code=4/0Ax"):
            req = b"GET " + path + b" HTTP/1.1\r\nHost: 127.0.0.1:53682\r\n\r\n"
            with socket.create_connection(srv.getsockname(), timeout=10) as c:
                c.sendall(req)
                c.shutdown(socket.SHUT_WR)
                resp = b""
                while True:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    resp += chunk
            self.assertEqual(got[-1], req)
            self.assertEqual(resp, b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\nsuccess" + bytes(range(256)))
        # nothing listening behind it (rclone not started yet, or gone): the connection is closed, the forwarder lives on
        dead = socket.socket()
        self.addCleanup(dead.close)
        dead.bind(("127.0.0.1", 0))  # and does not listen; held until the end, so that no other test gets the port
        srv2 = a.forward(("127.0.0.1", 0), dead.getsockname())
        self.addCleanup(srv2.close)
        for _ in range(2):
            with socket.create_connection(srv2.getsockname(), timeout=15) as c:
                self.assertEqual(c.recv(10), b"")


class VerifyConfTests(unittest.TestCase):
    """verify_conf.py with rclone and Google's tokeninfo faked: the fake rclone "refreshes" by writing a new access token
    into the tmpfs copy, as the real one does (rehearsed against a fake OAuth provider), and records what it was given."""

    NEW = "ya29.dummy-access-token-new"

    def setUp(self):
        self.v = load("verify_conf")
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp-rbverify-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.src, self.copy = tmp / "rclone.conf", tmp / "rc.conf"
        self.src.write_text(conf())
        self.v.COPY = str(self.copy)
        self.seen = []

    def fake_rclone(self, refresh=True, rc=0, listing="talos-etcd-backups/\nvelero/\n", stderr=""):
        def run():
            cp = configparser.ConfigParser(interpolation=None)
            cp.read(self.copy)
            t = json.loads(cp.get("gdrive", "token"))
            self.seen.append((dict(t), oct(os.stat(self.copy).st_mode & 0o777) if os.name == "posix" else None))
            if refresh:
                t["access_token"], t["expiry"] = self.NEW, "2026-12-15T17:00:00Z"
                cp.set("gdrive", "token", json.dumps(t))
                with open(self.copy, "w") as f:
                    cp.write(f)
            return unittest.mock.Mock(returncode=rc, stdout=listing if rc == 0 else "", stderr=stderr)
        return run

    def run_verify(self, info=None, error=None, text=None, **rclone):
        if text is not None:
            self.src.write_text(text)
        original = self.src.read_text()
        self.seen = []
        self.v.run_rclone = self.fake_rclone(**rclone)
        calls = []

        def tokeninfo(token):
            calls.append(token)
            if error:
                raise error
            return info if info is not None else {"scope": self.v.SCOPE, "azp": self.v.RCLONE_CLIENT, "aud": self.v.RCLONE_CLIENT}
        self.v.tokeninfo = tokeninfo
        code, out, err = captured(lambda: self.v.verify(src=str(self.src)))
        self.assertEqual(self.src.read_text(), original, "the config itself must never be modified")
        self.assertEqual(err, "", "nothing on stderr")
        for secret in SECRETS + (self.NEW, "OBSCURED-PW-VALUE", "OBSCURED-SALT-VALUE"):
            self.assertNotIn(secret, out)
        return code, out, calls

    def test_a_good_grant_verifies_through_a_forced_refresh(self):
        code, out, calls = self.run_verify()
        self.assertEqual(code, 0, out)
        (token, mode), = self.seen
        self.assertEqual(token, STORED)              # rclone got no usable access token: it had to refresh
        if os.name == "posix":
            self.assertEqual(mode, "0o600")          # the tmpfs copy
        self.assertEqual(calls, [self.NEW])          # the REFRESHED token is the one checked
        self.assertNotIn("talos-etcd-backups", out)  # no decrypted listing on the terminal

    def test_a_config_not_of_the_readback_shape_refuses_before_any_use(self):
        cluster_like = conf(token=AUTHORIZED, gdrive="type = drive\nclient_id = 1-x.apps.googleusercontent.com\n"
                                                     "client_secret = GOCSPX-cluster-secret\nscope = drive\n")
        cases = {
            "the cluster's config": (cluster_like, "gdrive-keys"),
            "scope drive": (conf(gdrive="type = drive\nscope = drive\n"), "gdrive-type-or-scope"),
            # mismatched grants: a live access token beside the refresh token would be used before any refresh
            "a stored access token": (conf(token=dict(STORED, access_token="ya29.live-broad-token",
                                                      expiry="2099-01-01T00:00:00Z")), "token-carries-an-access-token"),
            "placeholder not expired": (conf(token=dict(STORED, expiry="2099-01-01T00:00:00Z")), "token-carries-an-access-token"),
            "no refresh token": (conf(token={"access_token": V.PLACEHOLDER, "token_type": "Bearer", "expiry": V.EXPIRED}),
                                 "token-keys"),
            "an empty refresh token": (conf(token=dict(STORED, refresh_token="")), "token-has-no-refresh-token"),
            "a refresh token with spaces": (conf(token=dict(STORED, refresh_token="1//a b")), "token-has-no-refresh-token"),
            # rclone decodes the token JSON case-INsensitively: a live ACCESS_TOKEN beside the placeholder would be used
            "a case-variant token key": (conf(token=dict(STORED, ACCESS_TOKEN="ya29.live-broad-token")),
                                         "token-not-json-or-duplicate-keys"),
            "a case-variant key alone": (conf(token={"Access_Token": V.PLACEHOLDER, "token_type": "Bearer",
                                                     "refresh_token": "1//x", "expiry": V.EXPIRED}), "token-keys"),
            "a duplicate token key": ('{"access_token":"%s","access_token":"ya29.live-broad-token","token_type":"Bearer",'
                                      '"refresh_token":"1//x","expiry":"%s"}' % (V.PLACEHOLDER, V.EXPIRED),
                                      "token-not-json-or-duplicate-keys"),
            "an extra token field": (conf(token=dict(STORED, expires_in="3599")), "token-keys"),
            "a non-string field": (conf(token=dict(STORED, expiry=0)), "token-keys"),
            "another token type": (conf(token=dict(STORED, token_type="MAC")), "token-carries-an-access-token"),
            "token not json": (conf(token="not-json"), "token-not-json-or-duplicate-keys"),
            "a crypt value with a space": (conf().replace("OBSCURED-PW-VALUE", "OBSCURED PW"), "gdrive-crypt"),
            "a case-variant client key": (conf(gdrive="type = drive\nscope = drive.readonly\nClient_ID = x\n"), "gdrive-keys"),
            "a DEFAULT section": (conf(extra="[DEFAULT]\nclient_id = x\n\n"), "sections"),
            "another remote": (conf() + "\n[other]\ntype = drive\n", "sections"),
            "another crypt remote": (conf(crypt_remote="gdrive:elsewhere"), "gdrive-crypt"),
        }
        for name, (text, why) in cases.items():
            if text.startswith("{"):
                text = conf(token=text)
            code, out, calls = self.run_verify(text=text)
            self.assertEqual(code, 1, name)
            self.assertIn("FAIL readback-conf-not-the-readback-shape (%s)" % why, out, name)
            self.assertEqual((self.seen, calls), ([], []), name)  # neither rclone nor Google was asked
            self.assertNotIn("GOCSPX", out, name)
            self.assertNotIn("ya29.live-broad-token", out, name)

    def test_rclone_reads_a_canonical_rendering_never_the_files_text(self):
        noisy = ("# a comment\n[gdrive]\ntype=drive\n; another\nscope   =   drive.readonly\ntoken = %s\n\n\n[gdrive-crypt]\n"
                 "type = crypt\nremote = gdrive:ailab-backups\nfilename_encryption = standard\ndirectory_name_encryption = true\n"
                 "password = OBSCURED-PW-VALUE\npassword2 = OBSCURED-SALT-VALUE\n" % json.dumps(STORED, indent=1).replace("\n", " "))
        seen = []

        def run():
            seen.append(self.copy.read_text())
            return unittest.mock.Mock(returncode=1, stdout="", stderr="")
        self.src.write_text(noisy)
        self.v.run_rclone = run
        captured(lambda: self.v.verify(src=str(self.src)))
        self.assertEqual(seen, [self.v.canonical(self.v.parse(conf()))])
        self.assertNotIn("#", seen[0])

    def test_a_malformed_config_prints_no_line_of_it(self):
        for text in (conf() + "ya29.secret-in-a-broken-line\n",                       # a ParsingError quotes the line
                     conf() + "[gdrive]\ntoken = ya29.secret-in-a-duplicate\n",       # a duplicate section
                     "\x00" + conf()):
            code, out, calls = self.run_verify(text=text)
            self.assertEqual(code, 1, text[-40:])
            self.assertRegex(out.strip(), r"^FAIL readback-(verify-error \([A-Za-z]+\)|conf-not-the-readback-shape \([a-z-]+\))$")
            self.assertNotIn("secret-in", out)
            self.assertEqual((self.seen, calls), ([], []))

    def test_another_scope_or_client_is_a_wrong_grant(self):
        for info in ({"scope": "https://www.googleapis.com/auth/drive", "azp": self.v.RCLONE_CLIENT},
                     {"scope": self.v.SCOPE + " https://www.googleapis.com/auth/drive.file", "azp": self.v.RCLONE_CLIENT},
                     {"scope": "", "azp": self.v.RCLONE_CLIENT},
                     {"scope": self.v.SCOPE, "azp": "123-other.apps.googleusercontent.com"}):
            code, out, _ = self.run_verify(info=info)
            self.assertEqual(code, 3, (info, out))
        # what Google reported is printed (public identifiers), so a misread answer can be told from a wrong grant; only in
        # a fixed character set, and never the token
        code, out, _ = self.run_verify(info={"scope": "https://www.googleapis.com/auth/drive", "aud": "9-x.apps.googleusercontent.com"})
        self.assertEqual(out.strip().splitlines()[-1], "FAIL readback-token-grant-is-not-drive.readonly-for-rclones-client: "
                         "scopes https://www.googleapis.com/auth/drive; client (aud) 9-x.apps.googleusercontent.com")
        code, out, _ = self.run_verify(info={"scope": self.v.SCOPE + " x\x1b[2Jy", "azp": self.v.RCLONE_CLIENT})
        self.assertEqual(out.strip().splitlines()[-1], "FAIL readback-token-grant-is-not-drive.readonly-for-rclones-client: "
                         "scopes %s, <6 other characters>; client (azp) rclone's built-in" % self.v.SCOPE)
        code, out, _ = self.run_verify(info={"scope": "", "azp": ["not", "a", "string"]})
        self.assertIn("scopes none; client (azp) <0 other characters>", out)

    def test_an_unexercised_refresh_a_revoked_grant_or_wrong_crypt_is_not_verified(self):
        code, out, calls = self.run_verify(refresh=False)
        self.assertEqual(code, 1)
        self.assertIn("FAIL readback-token-not-refreshed", out)
        self.assertEqual(calls, [])
        code, out, _ = self.run_verify(rc=1, stderr="Failed to lsf: couldn't fetch token: invalid_grant: maybe token "
                                       "ya29.leaked-access-token-value revoked, refresh 1//leaked-refresh-token-value")
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "FAIL readback-conf-cannot-list (rclone exit 1; invalid_grant)")
        code, out, _ = self.run_verify(rc=7, stderr="something new: GOCSPX-anything token=abc")
        self.assertEqual(out.strip(), "FAIL readback-conf-cannot-list (rclone exit 7; unrecognised)")
        code, out, _ = self.run_verify(rc=1, stderr='Get "https://x": dial tcp: lookup www.googleapis.com: no such host')
        self.assertEqual(out.strip(), "FAIL readback-conf-cannot-list (rclone exit 1; network)")
        code, out, _ = self.run_verify(listing="specpulse-backups/\n")
        self.assertEqual(code, 1)
        self.assertIn("FAIL readback-conf-crypt-or-account-mismatch", out)

    def test_tokeninfo_failures_are_reported_without_the_token(self):
        code, out, _ = self.run_verify(error=urllib.error.HTTPError(self.v.TOKENINFO, 400, "bad", {}, io.BytesIO(b"{}")))
        self.assertEqual((code, "FAIL readback-tokeninfo-http-400" in out), (1, True))
        code, out, _ = self.run_verify(error=urllib.error.URLError("no route"))
        self.assertEqual((code, "FAIL readback-tokeninfo-unreachable" in out), (1, True))
        code, out, _ = self.run_verify(info=["not", "a", "map"])
        self.assertEqual((code, "FAIL readback-tokeninfo-unexpected" in out), (1, True))

    def test_the_readback_downloads_only_after_verifying_and_prints_fixed_codes(self):
        copies = []

        def run_copy(stamp, out):
            copies.append((stamp, out, self.copy.read_text()))
            return unittest.mock.Mock(returncode=self.copy_rc, stdout="", stderr=self.copy_err)
        self.v.run_copy = run_copy
        self.v.SRC = str(self.src)
        self.copy_rc, self.copy_err = 0, ""
        code, out, _ = self.run_verify_main(["copy", "20261215T101500Z"])
        self.assertEqual(code, 0, out)
        self.assertTrue(out.rstrip().endswith("PASS readback-downloaded"), out)
        (stamp, dest, used), = copies
        self.assertEqual((stamp, dest), ("20261215T101500Z", "/out"))
        self.assertIn(self.NEW, used)  # the download uses the copy holding the token tokeninfo just checked
        # a failed download: a fixed code, never rclone's text (it can name decrypted objects)
        copies.clear()
        self.copy_rc, self.copy_err = 3, "ERROR : customers.age: corrupted on transfer: ya29.leaked"
        code, out, _ = self.run_verify_main(["copy", "20261215T101500Z"])
        self.assertEqual(code, 1)
        self.assertEqual(out.strip().splitlines()[-1], "FAIL readback-download-failed (rclone exit 3; unrecognised)")
        self.assertNotIn("customers.age", out)
        # no download when the config does not verify, or the grant is wrong; a bad stamp runs nothing
        copies.clear()
        for kwargs, want in (({"refresh": False}, 1), ({"info": {"scope": "https://www.googleapis.com/auth/drive"}}, 3)):
            code, _, _ = self.run_verify_main(["copy", "20261215T101500Z"], **kwargs)
            self.assertEqual(code, want, kwargs)
        code, out, calls = self.run_verify_main(["copy", "20261215T1015Z;rm"])
        self.assertEqual((code, out.strip(), calls), (1, "FAIL bad-stamp", []))
        self.assertEqual(copies, [])
        self.assertEqual(self.run_verify_main(["copy"])[0], 2)

    def run_verify_main(self, argv, **kwargs):
        orig, self.v.verify = self.v.verify, lambda: orig(src=str(self.src))
        try:
            return self.run_verify_with(lambda: self.v.main(argv), **kwargs)
        finally:
            self.v.verify = orig

    def run_verify_with(self, fn, info=None, **rclone):
        self.seen = []
        self.v.run_rclone = self.fake_rclone(**rclone)
        calls = []

        def tokeninfo(token):
            calls.append(token)
            return info if info is not None else {"scope": self.v.SCOPE, "azp": self.v.RCLONE_CLIENT}
        self.v.tokeninfo = tokeninfo
        code, out, err = captured(fn)
        self.assertEqual(err, "")
        for secret in SECRETS + (self.NEW,):
            self.assertNotIn(secret, out)
        return code, out, calls

    def test_tokeninfo_is_asked_by_post_with_the_token_in_a_header_never_a_url(self):
        captured_req = []

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(req, timeout):
            captured_req.append(req)
            return Resp(json.dumps({"scope": self.v.SCOPE}).encode())
        with unittest.mock.patch("urllib.request.urlopen", urlopen):
            self.assertEqual(self.v.tokeninfo("ya29.t")["scope"], self.v.SCOPE)
        (req,) = captured_req
        self.assertEqual((req.get_method(), req.full_url), ("POST", self.v.TOKENINFO))
        self.assertEqual(req.get_header("Authorization"), "Bearer ya29.t")
        self.assertNotIn("ya29.t", req.full_url)


# A docker that plays each container of the helper: network inspect answers per STUB_NET; the auth run prints a paste block;
# the build run checks its mounts and writes the unverified file into the /out bind source; the verify run records which file
# was mounted and exits STUB_VERIFY_RC. Every call is logged with its arguments bracketed.
DOCKER_STUB = r'''#!/bin/bash
{ printf 'docker'; printf ' [%s]' "$@"; printf '\n'; } >> "$STUB_LOG"
if [ "$1" = network ] && [ "$2" = inspect ]; then
  # -f prints: <containers attached> <sp.run-host or -> <sp.run-pid or ->
  case "${STUB_NET:-}" in
    stale) [ "$3" = -f ] && echo "0 - -"; exit 0 ;;                     # an unlabelled leftover, nothing attached
    dead) [ "$3" = -f ] && echo "0 $(hostname) 999999999"; exit 0 ;;    # its run is gone
    live) [ "$3" = -f ] && echo "0 $(hostname) $STUB_LIVE_PID"; exit 0 ;;  # its run is alive, between its containers
    elsewhere) [ "$3" = -f ] && echo "0 another-host 1"; exit 0 ;;      # made on another host: cannot tell, refuse
    busy) [ "$3" = -f ] && echo "1 - -"; exit 0 ;;
    *) exit 1 ;;
  esac
fi
[ "$1" = run ] || exit 0
vol() { local want="$1" a; shift; for a in "$@"; do case "$a" in *":$want") printf '%s' "${a%":$want"}"; return 0 ;; esac; done; return 1; }
case "$*" in
  *authorize.py*) printf 'Paste the following into your remote machine --->\nBLOB\n<---End paste\n'; exit 0 ;;
  *build_conf.py*) out="$(vol /out "$@")" && esc="$(vol /escrow:ro "$@")" || exit 9
    cat > /dev/null
    case "$esc" in /*) [ -f "$esc" ] || exit 9 ;; *) exit 9 ;; esac
    printf 'unverified\n' > "$out/rclone.conf.unverified"; echo "PASS readback-conf-written (unverified)"; exit 0 ;;
  *verify_conf.py*) f="$(vol /c/rclone.conf:ro "$@")" || exit 9; echo "VERIFY $f" >> "$STUB_LOG"; exit "${STUB_VERIFY_RC:-0}" ;;
esac
exit 0
'''


@unittest.skipUnless(sys.platform.startswith("linux"), "runs the helper script under bash on Linux")
class ScriptRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(os.path.realpath(tempfile.mkdtemp(prefix="sp-rbrun-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        b = self.tmp / "bin"
        b.mkdir()
        (b / "docker").write_text(DOCKER_STUB)
        (b / "docker").chmod(0o755)
        self.log = self.tmp / "log"
        (self.tmp / "escrow").write_text("crypt_password: x\ncrypt_salt: y\n")
        self.rb = self.tmp / "rb"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("SP_", "STUB_"))}
        self.env.update(PATH="%s:%s" % (b, os.environ["PATH"]), HOME=str(self.tmp / "home"), STUB_LOG=str(self.log),
                        SP_READBACK_DIR=str(self.rb), SP_BACKUP_STATE=str(self.tmp / "state"),
                        SP_CRYPT_ESCROW=str(self.tmp / "escrow"))

    def run_script(self, *args, **env):
        self.log.write_text("")
        res = subprocess.run(["bash", str(SCRIPT), *args], env=dict(self.env, **env), cwd=str(self.tmp), capture_output=True,
                             text=True, timeout=120)
        return res, self.log.read_text()

    def files(self):
        return sorted(p.name for p in self.rb.iterdir()) if self.rb.exists() else None

    def test_a_verified_authorization_is_published_and_the_containers_are_confined(self):
        res, log = self.run_script()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.files(), ["rclone.conf"])
        self.assertIn("VERIFY %s/rclone.conf.unverified" % self.rb, log)  # verified under the unverified name
        auth = [ln for ln in log.splitlines() if "[--name]" in ln]
        self.assertEqual(len(auth), 1)
        self.assertIn("[-p] [127.0.0.1:53682:53683]", auth[0])
        self.assertEqual(log.count("[-p]"), 1)
        build = [ln for ln in log.splitlines() if "build_conf.py" in ln]
        self.assertEqual(len(build), 1)
        self.assertIn("[--network] [none]", build[0])
        self.assertIn("[%s:/escrow:ro]" % (self.tmp / "escrow"), build[0])
        self.assertIn("Done.", res.stderr)

    def test_a_wrong_grant_is_never_published_and_kept_for_the_owner_to_judge(self):
        # never deleted here: if Google's answer was misread, the owner does not sign in again
        res, _ = self.run_script(STUB_VERIFY_RC="3")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(self.files(), ["rclone.conf.unverified"])
        self.assertIn("https://myaccount.google.com/permissions", res.stderr)
        self.assertIn("do not authorize again", res.stderr)
        res, _ = self.run_script("verify", STUB_VERIFY_RC="3")
        self.assertEqual((res.returncode, self.files()), (1, ["rclone.conf.unverified"]))

    def test_an_unverified_config_stays_unpublished_until_verify_passes(self):
        res, _ = self.run_script(STUB_VERIFY_RC="1")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(self.files(), ["rclone.conf.unverified"])
        res, _ = self.run_script("verify", STUB_VERIFY_RC="1")
        self.assertEqual((res.returncode, self.files()), (1, ["rclone.conf.unverified"]))
        res, log = self.run_script("verify")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.files(), ["rclone.conf"])
        res, log = self.run_script()  # authorized already: no second sign-in
        self.assertEqual(res.returncode, 1)
        self.assertIn("readback-conf-exists", res.stderr)
        self.assertNotIn("authorize.py", log)
        res, log = self.run_script("verify", STUB_VERIFY_RC="3")  # re-verifying a published one that turned out wrong
        self.assertEqual(res.returncode, 1)
        self.assertIn("VERIFY %s/rclone.conf" % self.rb, log)
        self.assertIn("myaccount.google.com/permissions", res.stderr)

    def test_inside_the_state_directory_refuses_before_any_container(self):
        state = self.tmp / "state"
        state.mkdir(mode=0o700)
        (self.tmp / "state-alias").symlink_to(state)
        for rb, st in ((state / "rb", state), (state / "rb2", self.tmp / "state-alias")):  # compared by identity
            res, log = self.run_script(SP_READBACK_DIR=str(rb), SP_BACKUP_STATE=str(st))
            self.assertEqual(res.returncode, 1, rb)
            self.assertIn("FAIL readback-dir-inside-the-state-directory", res.stderr, rb)
            self.assertEqual(log, "", rb)

    def test_the_escrow_is_mounted_by_absolute_path_and_must_exist_before_the_sign_in(self):
        res, log = self.run_script(SP_CRYPT_ESCROW="escrow")  # relative to the working directory
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[%s:/escrow:ro]" % (self.tmp / "escrow"), log)
        shutil.rmtree(self.rb)
        res, log = self.run_script(SP_CRYPT_ESCROW=str(self.tmp / "missing"))
        self.assertEqual(res.returncode, 1)
        self.assertIn("FAIL escrow-unreadable", res.stderr)
        self.assertNotIn("authorize.py", log)

    def test_the_network_is_this_runs_own(self):
        # in use, or made by a run that is still alive (between its containers it has none attached), or on another host
        for mode in ("busy", "live", "elsewhere"):
            res, log = self.run_script(STUB_NET=mode, STUB_LIVE_PID=str(os.getpid()))  # this test process: alive
            self.assertEqual(res.returncode, 1, mode)
            self.assertIn("FAIL network-in-use", res.stderr, mode)
            self.assertNotIn("authorize.py", log, mode)
            self.assertNotIn("[network] [rm]", log, mode)  # neither now nor by the exit trap: it is not this run's
            self.assertNotIn("[network] [create]", log, mode)
            shutil.rmtree(self.rb, True)
        for mode in ("stale", "dead"):
            res, log = self.run_script(STUB_NET=mode)
            self.assertEqual(res.returncode, 0, (mode, res.stderr))
            rm = [i for i, ln in enumerate(log.splitlines()) if ln.startswith("docker [network] [rm]")]
            create, = [i for i, ln in enumerate(log.splitlines()) if ln.startswith("docker [network] [create]")]
            self.assertEqual(len(rm), 2, mode)  # the leftover, then this run's own at exit
            self.assertLess(rm[0], create)
            self.assertLess(create, rm[1])
            self.assertIn("[--label] [sp.run-pid=", log.splitlines()[create])
            shutil.rmtree(self.rb, True)


class ScriptContractTests(unittest.TestCase):
    TEXT = SCRIPT.read_text()
    CODE = TEXT.split("set -euo pipefail", 1)[1]

    def test_the_callback_is_published_on_loopback_only(self):
        self.assertEqual(re.findall(r'-p "([^"]+)"', self.TEXT), ["127.0.0.1:${PORT}:53683"])
        self.assertIsNone(re.search(r"--publish|\s-P\s|--network[ =]host", self.TEXT), "another publish")

    def test_it_asks_for_drive_readonly_and_never_touches_the_cluster_credentials(self):
        self.assertTrue("""'{"scope":"drive.readonly"}'""" in self.CODE, "the requested scope")
        for banned in ("rclone-config", "rclone-offsite-config", "client_id", "kubectl", "sops"):
            self.assertFalse(banned in self.CODE, banned)

    def test_the_escrow_reaches_only_the_network_less_build(self):
        lines = [ln for ln in self.TEXT.splitlines() if "/escrow" in ln and "docker run" in ln]
        self.assertEqual(len(lines), 1)
        self.assertIn("--network none", lines[0])
        self.assertIn("/escrow:ro", lines[0])

    def test_every_readback_proves_the_config_file_and_verifies_it_in_the_container_that_downloads(self):
        text = BACKUP.read_text()
        readback = text.split("  readback)", 1)[1].split("  drill)", 1)[0]
        self.assertIn('conf="$(sp_readback_conf "${SP_RCLONE_CONF:?', readback)
        self.assertLess(readback.index("sp_readback_conf"), readback.index("acquire_run_lock"))
        self.assertIn('-v "$(sp_hostpath "$conf"):/c/rclone.conf:ro"', readback)
        self.assertIn('--entrypoint python3 "$SP_READBACK_IMAGE"', readback)
        self.assertIn('-I /opt/sp/verify_conf.py copy "$stamp"', readback)
        for gone in ("RCLONE_IMAGE", "rclone copy", "run_rclone", "SP_RCLONE_CONF}"):
            self.assertNotIn(gone, readback)

    def test_the_authorization_runs_through_the_filter(self):
        auth = [ln for ln in self.TEXT.splitlines() if "authorize" in ln and "rclone" in ln and not ln.lstrip().startswith("#")]
        self.assertEqual(auth, [], "rclone authorize is run only by authorize.py")
        self.assertIn('--entrypoint python3 "$IMAGE" \\\n    -I /opt/sp/authorize.py "$blob" |', self.CODE)
        self.assertNotIn("socat", self.CODE)

    def test_the_image_is_pinned_by_digest_and_runs_no_package_manager(self):
        lines = [ln for ln in (HELPER / "Dockerfile").read_text().splitlines() if ln and not ln.startswith("#")]
        froms = [ln for ln in lines if ln.startswith("FROM ")]
        self.assertEqual(len(froms), 2)
        for ln in froms:
            self.assertRegex(ln, r"^FROM [a-z0-9./-]+:[0-9][A-Za-z0-9.-]*@sha256:[0-9a-f]{64}( AS [a-z]+)?$")
        self.assertIn("rclone/rclone:1.76.1@", froms[0])
        self.assertEqual([ln.split()[0] for ln in lines], ["FROM", "FROM", "COPY", "COPY"])  # no RUN


if __name__ == "__main__":
    unittest.main()
