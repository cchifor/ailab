"""The read-back Drive authorization helper (scripts/specpulse-readback-auth.sh, build_conf.py, verify_conf.py): the config is
read-only, independent of the cluster's OAuth client, carries the escrowed crypt values, is published only once verified, and
nothing secret is printed."""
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
import tempfile
import unittest
import unittest.mock
import urllib.error

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "specpulse-readback-auth.sh"
HELPER = REPO / "scripts" / "specpulse-readback-auth"


def load(name):
    spec = importlib.util.spec_from_file_location("sp_" + name, HELPER / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TOKEN = {"access_token": "ya29.dummy-access-token-old", "token_type": "Bearer", "refresh_token": "1//dummy-refresh-token-x",
         "expiry": "2026-12-15T16:00:00Z"}
PW, SALT = "p" * 40, "s" * 40
SECRETS = (PW, SALT, TOKEN["access_token"], TOKEN["refresh_token"])


def paste(body):
    return ("2026/12/15 NOTICE: Got code\nPaste the following into your remote machine --->\n%s\n<---End paste\n" % body)


def blob(m):
    return base64.b64encode(json.dumps(m).encode()).decode().rstrip("=")


def captured(fn):
    out, code = io.StringIO(), None
    with contextlib.redirect_stdout(out):
        try:
            code = fn()
        except SystemExit as e:
            code = e.code
    return code, out.getvalue()


class BuildConfTests(unittest.TestCase):
    def setUp(self):
        self.m = load("build_conf")
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp-rbauth-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "out").mkdir()
        self.m.OUT, self.m.FINAL = str(tmp / "out" / "rclone.conf.unverified"), str(tmp / "out" / "rclone.conf")
        self.m.ESCROW = str(tmp / "escrow")
        (tmp / "escrow").write_text("# escrow\ncrypt_password: %s\r\ncrypt_salt = '%s'\n" % (PW, SALT))
        self.m.obscure = lambda v: "OBSCURED-" + base64.urlsafe_b64encode(v[::-1].encode()).decode()

    def run_main(self, stdin):
        with unittest.mock.patch("sys.stdin", io.StringIO(stdin)):
            return captured(self.m.main)

    def test_the_config_is_read_only_with_rclones_own_client_and_the_escrowed_crypt(self):
        for form in (blob({"client_id": "", "client_secret": "", "token": json.dumps(TOKEN)}), json.dumps(TOKEN)):
            if os.path.exists(self.m.OUT):
                os.remove(self.m.OUT)
            code, out = self.run_main(paste(form))
            self.assertIsNone(code, out)
            self.assertTrue(out.startswith("PASS readback-conf-written (unverified)"), out)
            self.assertFalse(os.path.exists(self.m.FINAL))  # only the unverified name; the caller publishes after verify
            cp = configparser.ConfigParser(interpolation=None)
            cp.read(self.m.OUT)
            self.assertEqual(cp.sections(), ["gdrive", "gdrive-crypt"])
            g, c = dict(cp.items("gdrive")), dict(cp.items("gdrive-crypt"))
            self.assertEqual(set(g), {"type", "scope", "token"})  # no client_id/secret: rclone's built-in client
            self.assertEqual((g["type"], g["scope"]), ("drive", "drive.readonly"))
            self.assertEqual(json.loads(g["token"]), TOKEN)
            self.assertEqual(c, {"type": "crypt", "remote": "gdrive:ailab-backups", "filename_encryption": "standard",
                                 "directory_name_encryption": "true", "password": self.m.obscure(PW),
                                 "password2": self.m.obscure(SALT)})
            if os.name == "posix":
                self.assertEqual(oct(os.stat(self.m.OUT).st_mode & 0o777), "0o600")
            for secret in SECRETS + (self.m.obscure(PW), self.m.obscure(SALT)):
                self.assertNotIn(secret, out)
            for digest_of in (PW, SALT):  # not even a digest of the crypt values
                self.assertNotIn(hashlib.sha256(digest_of.encode()).hexdigest()[:8], out)

    def test_an_existing_config_verified_or_not_is_never_replaced(self):
        for existing in (self.m.FINAL, self.m.OUT):
            pathlib.Path(existing).write_text("keep")
            code, out = self.run_main(paste(json.dumps(TOKEN)))
            self.assertEqual(code, 1)
            self.assertIn("FAIL readback-conf-exists", out)
            self.assertEqual(pathlib.Path(existing).read_text(), "keep")
            os.remove(existing)

    def test_bad_input_refuses_and_writes_nothing(self):
        no_refresh = dict(TOKEN)
        del no_refresh["refresh_token"]
        cases = {
            "no paste block": ("Waiting for code...\n", "authorize-output-has-no-paste-block"),
            "blob without token": (paste(blob({"client_id": ""})), "authorize-blob-has-no-token"),
            "not base64": (paste("!!!not-base64!!!"), "authorize-blob-undecodable"),
            "token without refresh": (paste(json.dumps(no_refresh)), "token-has-no-refresh-token"),
        }
        for name, (stdin, want) in cases.items():
            code, out = self.run_main(stdin)
            self.assertEqual(code, 1, name)
            self.assertIn("FAIL " + want, out, name)
            self.assertFalse(os.path.exists(self.m.OUT), name)
        for text, want in (("crypt_password: x\n", "escrow-incomplete"),
                           ("crypt_password: x\ncrypt_password: y\ncrypt_salt: z\n", "escrow-duplicate-crypt_password")):
            pathlib.Path(self.m.ESCROW).write_text(text)
            code, out = self.run_main(paste(json.dumps(TOKEN)))
            self.assertIn("FAIL " + want, out)
            self.assertFalse(os.path.exists(self.m.OUT))


class VerifyConfTests(unittest.TestCase):
    """verify_conf.py with rclone and Google's tokeninfo faked: the fake rclone "refreshes" by writing a new access token
    into the tmpfs copy, as the real one does, and records the expiry it was given."""

    NEW = "ya29.dummy-access-token-new"

    def setUp(self):
        self.v = load("verify_conf")
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp-rbverify-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.src, self.copy = tmp / "rclone.conf", tmp / "rc.conf"
        self.src.write_text("[gdrive]\ntype = drive\nscope = drive.readonly\ntoken = %s\n\n[gdrive-crypt]\ntype = crypt\n"
                            "remote = gdrive:ailab-backups\npassword = x\npassword2 = y\n" % json.dumps(TOKEN))
        self.original = self.src.read_text()
        self.v.COPY = str(self.copy)
        self.seen_expiry = []

    def fake_rclone(self, refresh=True, rc=0, listing="talos-etcd-backups/\nvelero/\n", stderr=""):
        def run():
            cp = configparser.ConfigParser(interpolation=None)
            cp.read(self.copy)
            t = json.loads(cp.get("gdrive", "token"))
            self.seen_expiry.append(t["expiry"])
            if refresh:
                t["access_token"] = self.NEW
                cp.set("gdrive", "token", json.dumps(t))
                with open(self.copy, "w") as f:
                    cp.write(f)
            return unittest.mock.Mock(returncode=rc, stdout=listing if rc == 0 else "", stderr=stderr)
        return run

    def run_verify(self, info=None, error=None, **rclone):
        self.v.run_rclone = self.fake_rclone(**rclone)
        calls = []

        def tokeninfo(token):
            calls.append(token)
            if error:
                raise error
            return info if info is not None else {"scope": self.v.SCOPE, "azp": self.v.RCLONE_CLIENT, "aud": self.v.RCLONE_CLIENT}
        self.v.tokeninfo = tokeninfo
        code, out = captured(lambda: self.v.verify(src=str(self.src)))
        self.assertEqual(self.src.read_text(), self.original, "the config itself must never be modified")
        for secret in SECRETS + (self.NEW,):
            self.assertNotIn(secret, out)
        return code, out, calls

    def test_a_good_grant_verifies_through_a_forced_refresh(self):
        code, out, calls = self.run_verify()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.seen_expiry, [self.v.EXPIRED])  # rclone had to use the refresh token
        self.assertEqual(calls, [self.NEW])                   # the REFRESHED token is the one checked
        self.assertNotIn("talos-etcd-backups", out)           # no decrypted listing on the terminal

    def test_another_scope_or_client_is_a_wrong_grant(self):
        for info in ({"scope": "https://www.googleapis.com/auth/drive", "azp": self.v.RCLONE_CLIENT},
                     {"scope": self.v.SCOPE + " https://www.googleapis.com/auth/drive.file", "azp": self.v.RCLONE_CLIENT},
                     {"scope": "", "azp": self.v.RCLONE_CLIENT},
                     {"scope": self.v.SCOPE, "azp": "123-other.apps.googleusercontent.com"}):
            code, out, _ = self.run_verify(info=info)
            self.assertEqual(code, 3, (info, out))

    def test_an_unexercised_refresh_a_revoked_grant_or_wrong_crypt_is_not_verified(self):
        code, out, calls = self.run_verify(refresh=False)
        self.assertEqual(code, 1)
        self.assertIn("FAIL readback-token-not-refreshed", out)
        self.assertEqual(calls, [])
        code, out, _ = self.run_verify(rc=1, stderr="Failed to lsf: couldn't fetch token: invalid_grant: maybe token "
                                       "ya29.leaked-access-token-value revoked, refresh 1//leaked-refresh-token-value")
        self.assertEqual(code, 1)
        self.assertIn("FAIL readback-conf-cannot-list", out)
        self.assertIn("invalid_grant", out)
        self.assertNotIn("leaked", out)
        code, out, _ = self.run_verify(listing="specpulse-backups/\n")
        self.assertEqual(code, 1)
        self.assertIn("FAIL readback-conf-crypt-or-account-mismatch", out)

    def test_tokeninfo_failures_are_reported_without_the_token(self):
        code, out, _ = self.run_verify(error=urllib.error.HTTPError(self.v.TOKENINFO, 400, "bad", {}, io.BytesIO(b"{}")))
        self.assertEqual((code, "FAIL readback-tokeninfo-http-400" in out), (1, True))
        code, out, _ = self.run_verify(error=urllib.error.URLError("no route"))
        self.assertEqual((code, "FAIL readback-tokeninfo-unreachable" in out), (1, True))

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

    def test_the_config_is_published_only_after_it_verifies(self):
        settle = self.CODE.split("settle() {", 1)[1].split("\n}\n", 1)[0]
        ok, wrong = settle.split("0)", 1)[1].split("3)", 1)
        self.assertIn('mv -n "$pending" "$conf"', ok)
        self.assertNotIn("mv ", wrong)
        self.assertIn('rm -f "$pending"', wrong.split("*)", 1)[0])  # a wrong grant is deleted
        self.assertEqual(self.CODE.count('mv -n "$pending" "$conf"'), 1)

    def test_the_output_directory_is_proved_owner_only_and_kept_out_of_the_state_by_identity(self):
        self.assertIn('sp_owner_only_dir "${SP_READBACK_DIR:-$HOME/.sp-readback}"', self.CODE)
        self.assertIn('[ "$a" -ef "$state" ]', self.CODE)
        self.assertIn("readback-dir-inside-the-state-directory", self.CODE)


if __name__ == "__main__":
    unittest.main()
