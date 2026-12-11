"""pi-web's boot-time seed (kubernetes/apps/apps/pi-web/seed/seed-config.mjs).

The init container merges the three llm-router providers into Pi's models.json and fills in
default settings on every boot, over a volume the owner also edits through pi-web's Models panel.
So the merge must replace only the providers it owns, never a choice the owner made, and must stop
the pod rather than overwrite a file it cannot parse. Design:
docs/superpowers/specs/2026-12-11-pi-web-design.md, "Startup step seed-config".

Run: python -m unittest scripts.tests.test_pi_web_seed -v   (needs node on PATH; skipped otherwise)
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SEED_DIR = ROOT / "kubernetes" / "apps" / "apps" / "pi-web" / "seed"
SCRIPT = SEED_DIR / "seed-config.mjs"
MANAGED = {"llm-router-codex", "llm-router-claude", "llm-router-local"}
KEY_CMD = "!cat '/run/secrets/pi-web/router-key'"
NODE = shutil.which("node")


def run_seed(agent_dir):
    return subprocess.run([NODE, str(SCRIPT), str(agent_dir), str(SEED_DIR)],
                          capture_output=True, text=True, timeout=60)


@unittest.skipUnless(NODE, "node is not on PATH")
class SeedMerge(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.agent = self.tmp / ".pi" / "agent"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        self.agent.mkdir(parents=True, exist_ok=True)
        (self.agent / name).write_text(text, encoding="utf-8")

    def read_json(self, name):
        return json.loads((self.agent / name).read_text(encoding="utf-8"))

    def ok(self):
        r = run_seed(self.agent)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def test_fresh_dir(self):
        self.ok()
        self.assertEqual(set(self.read_json("models.json")["providers"]), MANAGED)
        s = self.read_json("settings.json")
        self.assertEqual(s["defaultProvider"], "llm-router-local")
        self.assertEqual(s["defaultModel"], "qwen3.8-27b")
        self.assertEqual(s["compaction"]["modelOverrides"]["llm-router-local/qwen3.8-27b"],
                         {"reserveTokens": 77824, "keepRecentTokens": 20000})

    # Pi itself reads these files leniently (model-config.ts: stripJsonComments(stripBom(...)); settings-manager.ts:
    # an empty settings.json is {}), so a file Pi accepts must not stop the pod at the next restart.
    def test_bom_and_trailing_comma_and_comment_models(self):
        self.write("models.json", '\ufeff{\n  // my proxy\n  "providers": {"my-proxy": {"baseUrl": "https://p/v1",'
                   ' "models": [{"id": "m1"},],},},\n}\n')
        self.ok()
        m = self.read_json("models.json")
        self.assertEqual(m["providers"]["my-proxy"], {"baseUrl": "https://p/v1", "models": [{"id": "m1"}]})
        self.assertTrue(MANAGED <= set(m["providers"]))

    def test_comment_marker_inside_a_string_is_kept(self):
        self.write("models.json", '{"providers": {"p": {"baseUrl": "https://h/v1//x", "models": []}}}')
        self.ok()
        self.assertEqual(self.read_json("models.json")["providers"]["p"]["baseUrl"], "https://h/v1//x")

    def test_bom_settings(self):
        self.write("settings.json", '\ufeff{"defaultProvider": "openai-codex", "defaultModel": "gpt-6"}')
        self.ok()
        self.assertEqual(self.read_json("settings.json")["defaultModel"], "gpt-6")

    def test_empty_settings_is_empty_object(self):
        self.write("settings.json", "")
        self.ok()
        self.assertEqual(self.read_json("settings.json")["defaultModel"], "qwen3.8-27b")

    def test_parse_error_names_the_file_not_its_content(self):
        # V8's JSON.parse message quotes the input around the error; a user provider may hold a literal key,
        # and the init container's stderr goes to the cluster's logs.
        self.write("models.json", '{"providers": {"p": {"apiKey": sk-SECRET-123}}}')
        r = run_seed(self.agent)
        self.assertEqual(r.returncode, 1)
        self.assertIn("models.json", r.stderr)
        self.assertNotIn("SECRET", r.stderr + r.stdout)

    def test_partial_default_pair_is_left_alone(self):
        # defaultProvider and defaultModel are one choice: seeding half of it would make a pair nobody chose.
        for mine in ({"defaultProvider": "openai-codex"}, {"defaultModel": "gpt-6"}):
            with self.subTest(mine=mine):
                self.write("settings.json", json.dumps(mine))
                self.ok()
                s = self.read_json("settings.json")
                self.assertEqual({k: s.get(k) for k in ("defaultProvider", "defaultModel")},
                                 {"defaultProvider": mine.get("defaultProvider"), "defaultModel": mine.get("defaultModel")})

    def test_keeps_user_provider(self):
        mine = {"baseUrl": "https://proxy.example/v1", "api": "openai-completions", "apiKey": "x",
                "models": [{"id": "m1"}]}
        self.write("models.json", json.dumps({
            "$schema": "https://pi.dev/schemas/models.schema.json",
            "providers": {"my-proxy": mine,
                          "llm-router-local": {"baseUrl": "https://old/v1", "models": [{"id": "old"}]}},
        }))
        self.ok()
        m = self.read_json("models.json")
        self.assertEqual(m["providers"]["my-proxy"], mine)
        self.assertEqual([x["id"] for x in m["providers"]["llm-router-local"]["models"]], ["qwen3.8-27b"])
        self.assertEqual(m["$schema"], "https://pi.dev/schemas/models.schema.json")
        self.assertEqual(set(m["providers"]), MANAGED | {"my-proxy"})

    def test_keeps_user_default(self):
        self.write("settings.json", json.dumps({
            "defaultProvider": "llm-router-codex", "defaultModel": "gpt-6-astra", "theme": "dark",
            "compaction": {"modelOverrides": {"llm-router-local/qwen3.8-27b": {"reserveTokens": 1}}},
        }))
        self.ok()
        s = self.read_json("settings.json")
        self.assertEqual(s["defaultProvider"], "llm-router-codex")
        self.assertEqual(s["defaultModel"], "gpt-6-astra")
        self.assertEqual(s["theme"], "dark")
        # an override the owner set is theirs too
        self.assertEqual(s["compaction"]["modelOverrides"]["llm-router-local/qwen3.8-27b"], {"reserveTokens": 1})

    def test_adds_missing_compaction_override(self):
        self.write("settings.json", json.dumps({"compaction": {"enabled": True}}))
        self.ok()
        s = self.read_json("settings.json")
        self.assertTrue(s["compaction"]["enabled"])
        self.assertIn("llm-router-local/qwen3.8-27b", s["compaction"]["modelOverrides"])

    def test_unparseable_models_fails_without_writing(self):
        self.write("models.json", "{not json")
        r = run_seed(self.agent)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("models.json", r.stderr)
        self.assertEqual((self.agent / "models.json").read_text(encoding="utf-8"), "{not json")
        self.assertFalse((self.agent / "settings.json").exists())

    def test_unparseable_settings_fails_without_writing(self):
        self.write("settings.json", "[1,")
        r = run_seed(self.agent)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("settings.json", r.stderr)
        self.assertEqual((self.agent / "settings.json").read_text(encoding="utf-8"), "[1,")
        self.assertFalse((self.agent / "models.json").exists())

    def test_non_object_models_fails_without_writing(self):
        self.write("models.json", '{"providers": []}')
        r = run_seed(self.agent)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("models.json", r.stderr)
        self.assertEqual((self.agent / "models.json").read_text(encoding="utf-8"), '{"providers": []}')

    def test_idempotent(self):
        self.ok()
        first = {n: (self.agent / n).read_bytes() for n in ("models.json", "settings.json")}
        self.ok()
        self.assertEqual(first, {n: (self.agent / n).read_bytes() for n in first})

    @unittest.skipIf(sys.platform == "win32", "POSIX file modes")
    def test_file_mode(self):
        self.ok()
        for n in ("models.json", "settings.json"):
            self.assertEqual(stat.S_IMODE(os.stat(self.agent / n).st_mode), 0o600, n)


class SeedContract(unittest.TestCase):
    """The seed data itself: every provider goes to the router with the mounted key, and none of
    them is Anthropic's built-in provider (Claude only through llm-router, ADR 0046)."""

    def setUp(self):
        self.p = json.loads((SEED_DIR / "models.router.json").read_text(encoding="utf-8"))["providers"]

    def test_seed_contract(self):
        self.assertEqual(set(self.p), MANAGED)
        self.assertNotIn("anthropic", self.p)
        for name, prov in self.p.items():
            self.assertEqual(prov["apiKey"], KEY_CMD, name)
            self.assertEqual(prov["baseUrl"], "https://router.chifor.me/v1", name)
        self.assertEqual(self.p["llm-router-codex"]["api"], "openai-responses")
        self.assertEqual(self.p["llm-router-claude"]["api"], "openai-completions")
        self.assertEqual(self.p["llm-router-local"]["api"], "openai-completions")

    def test_codex_is_the_subscription_pool(self):
        # Measured 2026-12-11 with the pi-web key through Pi 1.9: route pool-codex (the Codex subscriptions) serves
        # exactly these four. The router also serves gpt-6.1-sol/terra and gpt-5.6-sol/terra by name, but from its
        # pay-per-use OpenAI API account, whose upstream refused Pi's requests (400 invalid_request_error, the
        # body hidden) on both Responses and chat completions; they are left out (docs/runbooks/pi-web.md).
        codex = self.p["llm-router-codex"]
        self.assertEqual(codex["headers"], {"X-Router-Route": "pool-codex"})
        self.assertEqual([m["id"] for m in codex["models"]], ["gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-luna"])
        for m in codex["models"]:
            self.assertNotIn("api", m, m["id"])

    def test_codex_never_sends_effort_none(self):
        # ADR 0039: reasoning.effort "none" is an HTTP 400 through the router; `off: null` hides it.
        for m in self.p["llm-router-codex"]["models"]:
            self.assertIsNone(m["thinkingLevelMap"]["off"], m["id"])


if __name__ == "__main__":
    unittest.main()
