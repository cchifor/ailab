"""The registry_zot certbot deploy hook copies the renewed cert and never restarts zot.

A zot restart re-parses all storage before :443 opens (a 25-30 min outage), and zot v2.1.23+ swaps the
certificate in place by itself, so the hook only copies the pair and checks that zot serves the new
certificate. These tests render the template and run it under `sh` with stub `install`, `systemctl`,
`openssl` and `sleep` commands on PATH; every systemctl call is recorded.
"""

import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "ansible/roles/registry_zot/templates/zot-cert-deploy.sh.j2"

STUBS = {
    # install -o U -g G -m MODE SRC DEST: copy only.
    "install": '#!/bin/sh\nwhile [ $# -gt 2 ]; do shift; done\ncp "$1" "$2"\n',
    # Record every call; `is-active` answers from $ZOT_ACTIVE.
    "systemctl": (
        '#!/bin/sh\necho "$*" >> "$STUB_LOG"\n'
        'case "$1" in is-active) [ "$ZOT_ACTIVE" = 1 ] && exit 0 || exit 3;; esac\nexit 0\n'
    ),
    # x509: "fingerprint" = the first line of the PEM read from -in or stdin.
    # s_client: print what zot "serves" ($SERVED, empty = no answer).
    "openssl": (
        '#!/bin/sh\ncase "$1" in\n'
        '  s_client) echo "s_client $*" >> "$STUB_LOG"\n'
        '            [ "$SERVED" = STALL ] && exec /bin/sleep 300\n'
        '            [ -n "$SERVED" ] && cat "$SERVED"; exit 0;;\n'
        '  x509) in=""; while [ $# -gt 0 ]; do [ "$1" = -in ] && in="$2"; shift; done\n'
        '        if [ -n "$in" ]; then l=$(head -n 1 "$in"); else l=$(head -n 1); fi\n'
        '        [ -n "$l" ] || exit 1; echo "FP=$l";;\n'
        'esac\n'
    ),
    "sleep": "#!/bin/sh\nexit 0\n",
}


class CertHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live = self.tmp / "live/registry.example"
        self.certs = self.tmp / "etc-zot/certs"
        self.live.mkdir(parents=True)
        self.certs.mkdir(parents=True)
        (self.live / "fullchain.pem").write_text("NEW-CERT\nchain\n")
        (self.live / "privkey.pem").write_text("NEW-KEY\n")
        (self.certs / "tls.crt").write_text("OLD-CERT\n")
        bindir = self.tmp / "bin"
        bindir.mkdir()
        for name, body in STUBS.items():
            p = bindir / name
            p.write_text(body)
            p.chmod(p.stat().st_mode | stat.S_IXUSR)
        self.log = self.tmp / "calls.log"
        self.log.write_text("")
        self.path = f"{bindir}{os.pathsep}{os.environ['PATH']}"
        text = TEMPLATE.read_text()
        values = {
            "registry_zot_hostname": "registry.example",
            "registry_zot_config_dir": str(self.tmp / "etc-zot"),
            "registry_zot_user": "zot",
            "registry_zot_group": "zot",
            "registry_zot_port": "443",
        }
        rendered = re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: values[m.group(1)], text)
        self.assertNotIn("{{", rendered)
        rendered = rendered.replace("/etc/letsencrypt/live/", f"{self.tmp}/live/")
        self.hook = self.tmp / "zot-cert.sh"
        self.hook.write_text(rendered)

    def run_hook(self, active, served):
        env = dict(os.environ, PATH=self.path, STUB_LOG=str(self.log), ZOT_ACTIVE=active,
                   SERVED=served, ZOT_CERT_VERIFY_TRIES="3", ZOT_CERT_VERIFY_PAUSE="0",
                   ZOT_CERT_PROBE_TIMEOUT="1")
        return subprocess.run(["sh", str(self.hook)], env=env, capture_output=True, text=True, timeout=60)

    def systemctl_calls(self):
        return [l for l in self.log.read_text().splitlines() if not l.startswith("s_client")]

    def assert_never_restarts(self):
        for call in self.systemctl_calls():
            self.assertRegex(call, r"^is-active --quiet zot\.service$", "the hook must never restart or reload zot")

    def test_template_has_no_restart_or_reload(self):
        code = [l for l in TEMPLATE.read_text().splitlines() if not l.lstrip().startswith("#")]
        for word in ("restart", "reload", "kill", "stop"):
            self.assertFalse(any(re.search(rf"systemctl\b.*\b{word}", l) for l in code), word)

    def test_copies_pair_and_passes_when_zot_serves_the_new_cert(self):
        r = self.run_hook("1", str(self.live / "fullchain.pem"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.certs / "tls.crt").read_text(), "NEW-CERT\nchain\n")
        self.assertEqual((self.certs / "tls.key").read_text(), "NEW-KEY\n")
        self.assertIn("serves the renewed certificate", r.stdout)
        self.assert_never_restarts()

    def test_fails_without_restart_when_zot_keeps_the_old_cert(self):
        old = self.tmp / "old.pem"
        old.write_text("OLD-CERT\n")
        r = self.run_hook("1", str(old))
        self.assertEqual(r.returncode, 1)
        self.assertIn("NOT restarting", r.stderr)
        self.assertEqual(len([l for l in self.log.read_text().splitlines() if l.startswith("s_client")]), 3)
        self.assert_never_restarts()

    def test_fails_without_restart_when_zot_does_not_answer(self):
        r = self.run_hook("1", "")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no answer", r.stderr)
        self.assert_never_restarts()

    def test_a_stalled_handshake_is_bounded_and_fails_without_restart(self):
        # zot accepts the connection but never finishes TLS: each probe must be cut by `timeout`.
        start = time.monotonic()
        r = self.run_hook("1", "STALL")
        self.assertLess(time.monotonic() - start, 30, "the probe must be bounded")
        self.assertEqual(r.returncode, 1)
        self.assertIn("NOT restarting", r.stderr)
        self.assertEqual(len([l for l in self.log.read_text().splitlines() if l.startswith("s_client")]), 3)
        self.assert_never_restarts()

    def test_template_probes_through_timeout(self):
        code = [l for l in TEMPLATE.read_text().splitlines() if "s_client" in l and not l.lstrip().startswith("#")]
        self.assertTrue(code and all(re.search(r"\btimeout\s+\"\$probe\"\s+openssl s_client", l) for l in code), code)

    def test_zot_binds_all_addresses_so_the_loopback_probe_reaches_it(self):
        # The hook dials 127.0.0.1; if zot ever binds one address only, the hook must change with it.
        config = (TEMPLATE.parent / "config.json.j2").read_text()
        self.assertRegex(config, r'"address":\s*"0\.0\.0\.0"')

    def test_first_install_copies_and_skips_the_check(self):
        (self.certs / "tls.crt").unlink()
        r = self.run_hook("0", "")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.certs / "tls.crt").read_text(), "NEW-CERT\nchain\n")
        self.assertEqual([l for l in self.log.read_text().splitlines() if l.startswith("s_client")], [])
        self.assert_never_restarts()


if __name__ == "__main__":
    unittest.main()
