"""The pi-web seed extension under the REAL Pi, in the pinned pi-web image.

scripts/tests/test_pi_web_extension.py drives the extension with a fake `pi` and a fake pi-ai stream. That cannot
see a Pi upgrade change how extensions load (the import alias table), how `registerProvider` composes, or what
pi-ai's anthropic stream sends. This test runs the image named in kubernetes/apps/apps/pi-web/deployment.yaml
(`--network none`), loads the extension with Pi's own loader (scripts/tests/pi_web_real_pi_driver.mjs), registers the
provider the way Pi does at runtime, and asserts the request that leaves the stream, recorded by a loopback fake of
the router inside the container.

Needs docker and the image (about 260 MB, ghcr.io/agegr/pi-web). Off by default so the main script-tests run does
not pull it: set PI_WEB_REAL_PI=1 (the pi-web-real-pi workflow does; a Renovate bump of the image triggers it).
Run: PI_WEB_REAL_PI=1 python -m unittest scripts.tests.test_pi_web_real_pi -v
"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOYMENT = ROOT / "kubernetes" / "apps" / "apps" / "pi-web" / "deployment.yaml"
EXTENSIONS = ROOT / "kubernetes" / "apps" / "apps" / "pi-web" / "seed" / "extensions"
DRIVER_DIR = Path(__file__).resolve().parent
ENABLED = os.environ.get("PI_WEB_REAL_PI") == "1"
DOCKER = shutil.which("docker")
HINT = {"type": "ephemeral"}


def pinned_image():
    images = set(re.findall(r"image:\s*(ghcr\.io/agegr/pi-web:\S+@sha256:[0-9a-f]{64})", DEPLOYMENT.read_text()))
    assert len(images) == 1, f"expected one pi-web image across the containers, found {images}"
    return images.pop()


@unittest.skipUnless(ENABLED, "set PI_WEB_REAL_PI=1 to run the real-image test (docker, ghcr.io/agegr/pi-web)")
@unittest.skipUnless(DOCKER, "docker is not on PATH")
class RealPiLoadsTheExtension(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        image = pinned_image()
        env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
        have = subprocess.run([DOCKER, "image", "inspect", image], capture_output=True, env=env)
        if have.returncode != 0:
            pull = subprocess.run([DOCKER, "pull", "--quiet", image], capture_output=True, text=True, timeout=900, env=env)
            if pull.returncode != 0:
                raise AssertionError(f"cannot pull {image}: {pull.stderr[-500:]}")
        r = subprocess.run(
            [DOCKER, "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp", "--tmpfs", "/home/node",
             "--cap-drop=ALL", "--security-opt", "no-new-privileges", "--entrypoint", "node",
             "-v", f"{DRIVER_DIR}:/driver:ro", "-v", f"{EXTENSIONS}:/ext:ro", image,
             "/driver/pi_web_real_pi_driver.mjs", "/ext/router-claude-messages.js"],
            capture_output=True, text=True, timeout=180, env=env)
        if r.returncode != 0:
            raise AssertionError(f"driver failed in {image}: {r.stderr[-3000:]}")
        cls.result = json.loads(r.stdout)

    def request(self, turn):
        t = self.result["turns"][turn]
        self.assertEqual(t["stopReason"], "stop", t.get("errorMessage"))
        return t["request"]

    def test_pi_loads_the_extension_and_registers_only_the_provider(self):
        self.assertEqual(self.result["loadErrors"], [])
        self.assertEqual(self.result["extensions"], 1)
        self.assertEqual(self.result["registered"],
                         [{"name": "llm-router-claude", "api": "anthropic-messages", "keys": ["api", "streamSimple"]}])

    def test_base_stream_is_not_the_deprecated_alias(self):
        # Pi's alias table breaks the pi-ai subpath import inside extensions (the root alias matches by prefix), so the
        # stream comes from the aliased root's anthropicMessagesApi(). If a Pi release fixes the subpath, that is fine too.
        self.assertIn(self.result["baseSource"], ("api/anthropic-messages", "anthropicMessagesApi"))

    def test_only_the_newest_message_hint_survives_as_plain_ephemeral(self):
        body = self.request("plain")["body"]
        hints = [(i, j, b["cache_control"]) for i, m in enumerate(body["messages"])
                 for j, b in enumerate(m["content"]) if "cache_control" in b]
        self.assertEqual(hints, [(2, 1, HINT)])
        self.assertNotIn("cache_control", json.dumps(body["system"]))
        self.assertNotIn("cache_control", json.dumps(body["tools"]))

    def test_body_has_no_betas_thinking_or_metadata(self):
        body = self.request("plain")["body"]
        for key in ("betas", "thinking", "metadata"):
            self.assertNotIn(key, body)

    def test_no_anthropic_beta_header_and_route_and_thread_headers(self):
        h = self.request("plain")["headers"]
        self.assertNotIn("anthropic-beta", h)
        self.assertEqual(h["x-router-route"], "pool-claude")
        self.assertEqual(h["thread-id"], "sess-1")

    def test_anthropic_beta_is_removed_in_any_letter_case(self):
        h = self.request("mixedCaseBeta")["headers"]
        self.assertEqual([k for k in h if k.lower() == "anthropic-beta"], [])
        self.assertEqual(h["thread-id"], "sess-2")

    def test_a_session_id_the_router_would_refuse_is_not_sent(self):
        h = self.request("badSession")["headers"]
        self.assertNotIn("thread-id", h)
        self.assertEqual(h["x-router-route"], "pool-claude")


if __name__ == "__main__":
    unittest.main()
