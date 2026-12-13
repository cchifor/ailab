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
SEED_HARNESS = Path(__file__).resolve().parent / "pi_web_seed_harness.mjs"
EXTERNAL_AGENTS = ["claude-code", "claude-code-writer", "codex-exec", "codex-exec-writer", "cursor-agent",
                   "cursor-agent-writer", "researcher", "evidence-auditor"]
MANAGED = {"llm-router-codex", "llm-router-claude", "llm-router-local"}
KEY_CMD = "!cat '/run/secrets/pi-web/router-key'"
NODE = shutil.which("node")


def run_seed(agent_dir):
    return subprocess.run([NODE, str(SCRIPT), str(agent_dir), str(SEED_DIR)],
                          capture_output=True, text=True, timeout=60)


def owner_notes(out):
    """The seed's lines about restriction keys that are the owner's (changed, removed, or there before the seed)."""
    return [l for l in out.splitlines() if l.startswith("seed-config: ") and "owner" in l]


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


class SeedLists(unittest.TestCase):
    """settings.json `extensions` and `packages` are lists the owner also edits (pi-web's plugins panel writes
    `packages`). The seed manages only the entries it wrote, recorded in pi-web-seed-state.json: it upgrades or
    removes those when the defaults change, and never touches an entry the owner added, changed or removed.
    Design: docs/superpowers/plans/2026-12-12-claude-native-messages.md, ruling R7."""

    EXT = "/etc/pi-web/extensions/router-claude-messages.js"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.agent = self.tmp / ".pi" / "agent"
        self.seed = self.tmp / "seed"
        shutil.copytree(SEED_DIR, self.seed)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def defaults(self, **lists):
        d = json.loads((self.seed / "settings.defaults.json").read_text(encoding="utf-8"))
        for key in ("extensions", "packages"):
            d.pop(key, None)
        d.update(lists)
        (self.seed / "settings.defaults.json").write_text(json.dumps(d), encoding="utf-8")

    def settings(self, value=None):
        path = self.agent / "settings.json"
        if value is None:
            return json.loads(path.read_text(encoding="utf-8"))
        self.agent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def boot(self, ok=True):
        r = subprocess.run([NODE, str(SCRIPT), str(self.agent), str(self.seed)],
                           capture_output=True, text=True, timeout=60)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def test_seeds_lists_into_fresh_settings(self):
        self.defaults(extensions=[self.EXT], packages=["npm:pi-subagents@0.90.0", "npm:@narumitw/pi-plan-mode@0.66.0"])
        self.boot()
        s = self.settings()
        self.assertEqual(s["extensions"], [self.EXT])
        self.assertEqual(s["packages"], ["npm:pi-subagents@0.90.0", "npm:@narumitw/pi-plan-mode@0.66.0"])
        state = json.loads((self.agent / "pi-web-seed-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["lists"]["packages"], s["packages"])

    def test_state_file_mode_0600(self):
        if os.name == "nt":
            self.skipTest("POSIX modes")
        self.defaults(packages=["npm:pi-subagents@0.90.0"])
        self.boot()
        self.assertEqual(stat.S_IMODE((self.agent / "pi-web-seed-state.json").stat().st_mode), 0o600)

    def test_managed_package_upgraded_when_defaults_bump(self):
        self.defaults(packages=["npm:pi-subagents@0.90.0", "npm:@scope/other@1.0.0"])
        self.boot()
        self.defaults(packages=["npm:pi-subagents@0.91.0", "npm:@scope/other@1.0.1"])
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:pi-subagents@0.91.0", "npm:@scope/other@1.0.1"])

    def test_managed_entry_removed_when_defaults_drop_it(self):
        self.defaults(packages=["npm:pi-subagents@0.90.0", "npm:@juicesharp/rpiv-todo@2.16.0"])
        self.boot()
        self.defaults(packages=["npm:@juicesharp/rpiv-todo@2.16.0"])
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:@juicesharp/rpiv-todo@2.16.0"])

    def test_extension_entry_removed_when_defaults_drop_it(self):
        # The rollback path: a later seed without the extension removes the path it had added.
        self.defaults(extensions=[self.EXT])
        self.boot()
        self.defaults(extensions=[])
        self.boot()
        self.assertEqual(self.settings()["extensions"], [])

    def test_owner_changed_pin_is_kept(self):
        self.defaults(packages=["npm:pi-subagents@0.90.0"])
        self.boot()
        s = self.settings()
        s["packages"] = ["npm:pi-subagents@0.95.0"]
        self.settings(s)
        self.defaults(packages=["npm:pi-subagents@0.91.0"])
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:pi-subagents@0.95.0"])

    def test_owner_added_entry_is_kept(self):
        self.settings({"packages": ["npm:owner-thing@1.0.0", {"source": "git:github.com/o/p@v1", "skills": []}],
                       "extensions": ["/home/node/my-ext.ts"]})
        self.defaults(extensions=[self.EXT], packages=["npm:pi-subagents@0.90.0"])
        self.boot()
        s = self.settings()
        self.assertEqual(s["packages"], ["npm:owner-thing@1.0.0", {"source": "git:github.com/o/p@v1", "skills": []},
                                         "npm:pi-subagents@0.90.0"])
        self.assertEqual(s["extensions"], ["/home/node/my-ext.ts", self.EXT])
        self.defaults(extensions=[], packages=[])
        self.boot()
        s = self.settings()
        self.assertEqual(s["packages"], ["npm:owner-thing@1.0.0", {"source": "git:github.com/o/p@v1", "skills": []}])
        self.assertEqual(s["extensions"], ["/home/node/my-ext.ts"])

    def test_owner_pin_present_before_first_seed_wins(self):
        self.settings({"packages": ["npm:pi-subagents@0.80.0"]})
        self.defaults(packages=["npm:pi-subagents@0.90.0"])
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:pi-subagents@0.80.0"])

    def test_owner_removed_managed_entry_not_readded(self):
        self.defaults(packages=["npm:pi-subagents@0.90.0", "npm:@juicesharp/rpiv-todo@2.16.0"])
        self.boot()
        s = self.settings()
        s["packages"] = ["npm:@juicesharp/rpiv-todo@2.16.0"]
        self.settings(s)
        self.boot()
        self.defaults(packages=["npm:pi-subagents@0.91.0", "npm:@juicesharp/rpiv-todo@2.16.0"])
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:@juicesharp/rpiv-todo@2.16.0"])

    def test_object_form_matched_by_source(self):
        self.settings({"packages": [{"source": "npm:pi-subagents@0.88.0", "skills": []}]})
        self.defaults(packages=["npm:pi-subagents@0.90.0"])
        self.boot()
        self.assertEqual(self.settings()["packages"], [{"source": "npm:pi-subagents@0.88.0", "skills": []}])

    def test_no_duplicates(self):
        self.defaults(extensions=[self.EXT], packages=["npm:pi-subagents@0.90.0"])
        for _ in range(3):
            self.boot()
        s = self.settings()
        self.assertEqual(s["extensions"], [self.EXT])
        self.assertEqual(s["packages"], ["npm:pi-subagents@0.90.0"])

    def state(self, value=None):
        path = self.agent / "pi-web-seed-state.json"
        if value is None:
            return json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps(value), encoding="utf-8")

    # A crash between the seed's writes (R18): models.json, the state with `pending`, settings.json, the final
    # state. The state is set by hand to what each crash point leaves behind.
    A = ["npm:pi-subagents@0.90.0"]
    B = ["npm:pi-subagents@0.91.0", "npm:@juicesharp/rpiv-todo@2.16.0"]

    def crashed(self, settings_written):
        self.defaults(packages=self.A)
        self.boot()
        self.defaults(packages=self.B)
        st = self.state()
        st["pending"] = {"extensions": [], "packages": self.B}
        self.state(st)
        if settings_written:
            s = self.settings()
            s["packages"] = list(self.B)
            self.settings(s)

    def test_crash_before_settings_write_recovers(self):
        self.crashed(settings_written=False)
        self.boot()
        self.assertEqual(self.settings()["packages"], self.B)
        st = self.state()
        self.assertNotIn("pending", st)
        self.assertEqual(st["lists"]["packages"], self.B)
        self.assertEqual(st["removed"]["packages"], [])

    def test_crash_after_settings_write_recovers(self):
        self.crashed(settings_written=True)
        self.boot()
        self.assertEqual(self.settings()["packages"], self.B)
        st = self.state()
        self.assertNotIn("pending", st)
        self.assertEqual(st["lists"]["packages"], self.B)
        self.assertEqual(st["removed"]["packages"], [])
        # still managed: the next bump upgrades it
        self.defaults(packages=["npm:pi-subagents@0.92.0", "npm:@juicesharp/rpiv-todo@2.16.0"])
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:pi-subagents@0.92.0", "npm:@juicesharp/rpiv-todo@2.16.0"])

    def test_every_write_leaves_no_pending(self):
        self.defaults(packages=self.A)
        self.boot()
        self.assertNotIn("pending", self.state())

    def test_unknown_state_version_stops_pod(self):
        self.defaults(packages=self.A)
        self.boot()
        st = self.state()
        st["version"] = 2
        self.state(st)
        before = (self.agent / "settings.json").read_bytes()
        r = self.boot(ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("version", r.stderr)
        self.assertEqual((self.agent / "settings.json").read_bytes(), before)

    # Crash points simulated through the seed's own planning step (seedPlan): the harness prints what the seed would
    # write, and the test publishes only the writes that happened before the crash (codex impl review, finding 2).
    def plan(self):
        r = subprocess.run([NODE, str(SEED_HARNESS), str(SCRIPT), str(self.agent), str(self.seed)],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def crash_after(self, boundary):
        p = self.plan()
        self.agent.mkdir(parents=True, exist_ok=True)
        (self.agent / "models.json").write_text(json.dumps(p["models"]), encoding="utf-8")
        self.state(p["pendingState"])
        if boundary in ("settings", "config", "agents"):
            self.settings(p["settings"])
        if boundary in ("config", "agents") and p["subagentConfig"] is not None:
            self.config(p["subagentConfig"])
        if boundary == "agents" and p["agentsSettings"] is not None:
            path = self.agent / "agents" / "settings.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(p["agentsSettings"]), encoding="utf-8")

    def test_double_crash_during_rollback_keeps_ownership(self):
        # Install crashes after settings; the rollback (defaults drop the extension) crashes after its pending write.
        self.defaults(extensions=[self.EXT])
        self.crash_after("settings")
        self.defaults(extensions=[])
        self.crash_after("pending")
        self.boot()
        self.assertEqual(self.settings()["extensions"], [])
        self.assertNotIn("pending", self.state())

    def test_crash_points_converge_for_upgrade(self):
        for boundary in ("pending", "settings"):
            with self.subTest(boundary=boundary):
                self.tearDown(); self.setUp()
                self.defaults(packages=self.A)
                self.boot()
                self.defaults(packages=self.B)
                self.crash_after(boundary)
                self.boot()
                self.assertEqual(self.settings()["packages"], self.B)
                self.assertEqual(self.state()["lists"]["packages"], self.B)

    def test_owner_entry_wins_over_managed_same_package(self):
        # managed p@1, owner adds p@3, defaults move to p@2: only the owner's p@3 stays, and it is not managed.
        self.defaults(packages=["npm:p@1.0.0"])
        self.boot()
        s = self.settings()
        s["packages"] = ["npm:p@1.0.0", "npm:p@3.0.0"]
        self.settings(s)
        self.defaults(packages=["npm:p@2.0.0"])
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:p@3.0.0"])
        self.assertEqual(self.state()["lists"]["packages"], [])
        self.defaults(packages=["npm:p@3.0.0"])
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:p@3.0.0"])
        self.defaults(packages=[])
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:p@3.0.0"])

    # A file that is gone or empty (an owner reset, the "stuck in Init" repair, a power cut) is not the owner
    # removing every entry: the defaults come back (final review, finding 1).
    def test_missing_or_empty_settings_restores_defaults(self):
        for how in ("delete", "empty"):
            with self.subTest(how=how):
                self.tearDown(); self.setUp()
                self.defaults(extensions=[self.EXT], packages=self.A)
                self.boot()
                path = self.agent / "settings.json"
                path.unlink() if how == "delete" else path.write_text("", encoding="utf-8")
                self.boot()
                s = self.settings()
                self.assertEqual(s["extensions"], [self.EXT])
                self.assertEqual(s["packages"], self.A)
                self.assertEqual(self.state()["removed"]["packages"], [])
                self.assertEqual(self.state()["removed"]["extensions"], [])

    # A lost state file: entries equal to a current default are the seed's again, so a later defaults change still
    # upgrades or removes them (final review, finding 2). Other entries stay the owner's.
    def test_state_less_boot_adopts_entries_equal_to_defaults(self):
        self.defaults(extensions=[self.EXT], packages=self.A)
        self.boot()
        s = self.settings()
        s["packages"].append("npm:owner-pkg@1.0.0")
        self.settings(s)
        (self.agent / "pi-web-seed-state.json").unlink()
        self.boot()
        self.defaults(extensions=[], packages=self.B)
        self.boot()
        s = self.settings()
        self.assertEqual(s["extensions"], [])
        # the adopted entry is upgraded in place, the owner's stays, the new default is appended
        self.assertEqual(s["packages"], ["npm:pi-subagents@0.91.0", "npm:owner-pkg@1.0.0", "npm:@juicesharp/rpiv-todo@2.16.0"])

    def test_state_less_boot_keeps_a_differing_owner_entry(self):
        self.defaults(packages=self.A)
        self.settings({"packages": ["npm:pi-subagents@0.89.0"]})
        self.boot()
        self.defaults(packages=self.B)
        self.boot()
        self.assertEqual(self.settings()["packages"], ["npm:pi-subagents@0.89.0", "npm:@juicesharp/rpiv-todo@2.16.0"])

    def test_malformed_state_containers_stop_pod(self):
        self.defaults(packages=self.A)
        self.boot()
        before = (self.agent / "settings.json").read_bytes()
        for bad in ({"version": 1, "lists": None}, {"version": 1, "lists": []}, {"version": 1, "removed": "x"},
                    {"version": 1, "pending": 5}, ["not", "an", "object"]):
            with self.subTest(bad=bad):
                self.state(bad)
                r = self.boot(ok=False)
                self.assertEqual(r.returncode, 1)
                self.assertIn("pi-web-seed-state.json", r.stderr)
                self.assertEqual((self.agent / "settings.json").read_bytes(), before)

    def test_non_array_list_stops_pod(self):
        self.settings({"packages": "npm:pi-subagents@0.90.0"})
        before = (self.agent / "settings.json").read_bytes()
        self.defaults(packages=["npm:pi-subagents@0.90.0"])
        r = self.boot(ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn('"packages" is not a list', r.stderr)
        self.assertEqual((self.agent / "settings.json").read_bytes(), before)
        self.assertFalse((self.agent / "models.json").exists())

    def test_unparseable_state_stops_pod(self):
        self.defaults(packages=["npm:pi-subagents@0.90.0"])
        self.boot()
        (self.agent / "pi-web-seed-state.json").write_text("{not json", encoding="utf-8")
        r = self.boot(ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("pi-web-seed-state.json", r.stderr)


class SeedSubagents(SeedLists):
    """pi-subagents' restrictions (ruling R19): settings.json `subagents.agentOverrides` is merged per agent and
    extensions/subagent/config.json per top-level key, with the same ownership rules as the lists: the seed changes
    only what it wrote, an owner's entry for the same agent or key wins, and what the owner deleted stays deleted."""

    CONFIG = {"disabledFeatures": ["external-machines", "session-sharing"], "globalConcurrencyLimit": 4,
              "maxActiveAsyncRunsPerSession": 2}

    def config(self, value=None):
        path = self.agent / "extensions" / "subagent" / "config.json"
        if value is None:
            return json.loads(path.read_text(encoding="utf-8"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def seed_config(self, value):
        (self.seed / "subagent.config.json").write_text(json.dumps(value), encoding="utf-8")

    def overrides(self, value):
        d = json.loads((self.seed / "settings.defaults.json").read_text(encoding="utf-8"))
        d["subagents"] = {"agentOverrides": value}
        (self.seed / "settings.defaults.json").write_text(json.dumps(d), encoding="utf-8")

    def test_subagent_config_seeded_and_managed(self):
        self.seed_config(self.CONFIG)
        self.boot()
        self.assertEqual(self.config(), self.CONFIG)
        mode = stat.S_IMODE((self.agent / "extensions" / "subagent" / "config.json").stat().st_mode)
        self.assertEqual(mode, 0o600)
        c = self.config()
        c["globalConcurrencyLimit"] = 8                 # the owner's own value
        del c["disabledFeatures"]                       # the owner removes a managed key
        c["ownerKey"] = True
        self.config(c)
        self.seed_config({**self.CONFIG, "globalConcurrencyLimit": 3, "maxActiveAsyncRunsPerSession": 1})
        self.boot()
        self.assertEqual(self.config(), {"globalConcurrencyLimit": 8, "maxActiveAsyncRunsPerSession": 1, "ownerKey": True})
        self.seed_config({"disabledFeatures": ["external-machines"], "globalConcurrencyLimit": 3})
        self.boot()                                     # a key the defaults drop goes, an owner removal stays
        self.assertEqual(self.config(), {"globalConcurrencyLimit": 8, "ownerKey": True})

    def test_missing_or_empty_config_restores_restrictions(self):
        for how in ("delete", "empty"):
            with self.subTest(how=how):
                self.tearDown(); self.setUp()
                self.seed_config(self.CONFIG)
                self.overrides({"cursor-agent": {"disabled": True}})
                self.boot()
                path = self.agent / "extensions" / "subagent" / "config.json"
                path.unlink() if how == "delete" else path.write_text("", encoding="utf-8")
                self.boot()
                self.assertEqual(self.config(), self.CONFIG)
                self.assertEqual(self.settings()["subagents"]["agentOverrides"], {"cursor-agent": {"disabled": True}})

    def test_no_config_file_without_defaults(self):
        (self.seed / "subagent.config.json").unlink()
        self.boot()
        self.assertFalse((self.agent / "extensions").exists())

    def test_agent_overrides_merged_per_agent(self):
        self.overrides({"claude-code": {"disabled": True}, "researcher": {"disabled": True}})
        self.settings({"subagents": {"disableBuiltins": False,
                                     "agentOverrides": {"claude-code": {"disabled": False}, "scout": {"model": "x"}}}})
        self.boot()
        self.assertEqual(self.settings()["subagents"], {"disableBuiltins": False, "agentOverrides": {
            "claude-code": {"disabled": False}, "scout": {"model": "x"}, "researcher": {"disabled": True}}})
        self.overrides({"claude-code": {"disabled": True}, "cursor-agent": {"disabled": True}})
        self.boot()                                     # researcher was the seed's: it goes; the owner's stay
        self.assertEqual(self.settings()["subagents"]["agentOverrides"], {
            "claude-code": {"disabled": False}, "scout": {"model": "x"}, "cursor-agent": {"disabled": True}})

    def test_owner_deleted_override_stays_deleted(self):
        self.overrides({"researcher": {"disabled": True}, "cursor-agent": {"disabled": True}})
        self.boot()
        s = self.settings()
        del s["subagents"]["agentOverrides"]["researcher"]
        self.settings(s)
        self.boot()
        self.assertEqual(self.settings()["subagents"]["agentOverrides"], {"cursor-agent": {"disabled": True}})

    def test_malformed_subagent_settings_stop_pod(self):
        self.boot()
        before = (self.agent / "settings.json").read_bytes()
        for bad in ({"subagents": []}, {"subagents": {"agentOverrides": "x"}}):
            with self.subTest(bad=bad):
                self.settings(bad)
                bad_bytes = (self.agent / "settings.json").read_bytes()
                r = self.boot(ok=False)
                self.assertEqual(r.returncode, 1)
                self.assertIn("settings.json", r.stderr)
                self.assertEqual((self.agent / "settings.json").read_bytes(), bad_bytes)
        self.settings(json.loads(before))
        self.config(["not", "an", "object"])
        r = self.boot(ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("config.json", r.stderr)

    def test_crash_points_converge_for_config(self):
        for boundary in ("pending", "settings", "config"):
            with self.subTest(boundary=boundary):
                self.tearDown(); self.setUp()
                self.seed_config(self.CONFIG)
                self.boot()
                self.seed_config({"globalConcurrencyLimit": 2})
                self.crash_after(boundary)
                self.boot()
                self.assertEqual(self.config(), {"globalConcurrencyLimit": 2})

    # Minor 3 (byte-equality identity): a restriction the owner, or the model through its write tool, changed or
    # removed is the owner's from then on, silently. The seed now names each such key in its log, never its value.
    def test_owner_restriction_keys_logged_by_name_only(self):
        self.seed_config(self.CONFIG)
        self.overrides({"claude-code": {"disabled": True}, "researcher": {"disabled": True}})
        r = self.boot()
        self.assertNotIn("owner", r.stdout + r.stderr)            # all managed: nothing to report
        c = self.config()
        c["globalConcurrencyLimit"] = 77                          # a model edit looks the same as an owner's
        del c["disabledFeatures"]
        self.config(c)
        s = self.settings()
        s["subagents"]["agentOverrides"]["claude-code"] = {"disabled": False, "note": "VALUE-MARK-1"}
        self.settings(s)
        r = self.boot()
        out = r.stdout + r.stderr
        lines = owner_notes(r.stdout)
        self.assertTrue(any("globalConcurrencyLimit" in l and "differs" in l for l in lines), out)
        self.assertTrue(any("disabledFeatures" in l and "removed" in l for l in lines), out)
        self.assertTrue(any('"claude-code"' in l and "differs" in l for l in lines), out)
        self.assertFalse(any("researcher" in l for l in lines), out)     # still managed
        self.assertFalse(any("maxActiveAsyncRunsPerSession" in l for l in lines), out)
        self.assertFalse(any("77" in l or "false" in l for l in lines), lines)           # key names, never values
        self.assertNotIn("VALUE-MARK-1", out)
        # the edits stay the owner's on the next boot, and are named again
        r = self.boot()
        self.assertEqual(self.config()["globalConcurrencyLimit"], 77)
        self.assertTrue(any("globalConcurrencyLimit" in l for l in owner_notes(r.stdout)), r.stdout)

    def test_owner_value_present_before_the_seed_is_logged(self):
        # No state file: a key already there with another value was never the seed's.
        self.config({"globalConcurrencyLimit": 9})
        self.seed_config(self.CONFIG)
        r = self.boot()
        self.assertEqual(self.config()["globalConcurrencyLimit"], 9)
        lines = owner_notes(r.stdout)
        self.assertTrue(any("globalConcurrencyLimit" in l and "differs" in l for l in lines), r.stdout)
        self.assertFalse(any("9" in l for l in lines), lines)


class SeedAgentsSettings(unittest.TestCase):
    """~/.pi/agent/agents/settings.json, the switch and limits of pi-web's built-in `Agent` tool (ADR 0048). The seed
    manages its keys one by one like the subagent config (R19), with three rules of its own: pi-web reads the file with
    a plain JSON.parse and treats any failure as "built-in subagents off", so the seed writes strict JSON, keeps
    `version: 1`, and leaves a file it cannot read the way pi-web does (or with another version) untouched, logged by
    name. `builtInEnabled` is NOT seeded: it stays the owner's switch in Settings > Agents."""

    # The helpers of the classes above, without re-running their tests.
    setUp, tearDown, boot, settings, state, plan, crash_after = (
        SeedLists.setUp, SeedLists.tearDown, SeedLists.boot, SeedLists.settings, SeedLists.state, SeedLists.plan,
        SeedLists.crash_after)
    config = SeedSubagents.config

    def agents_path(self):
        return self.agent / "agents" / "settings.json"

    def agents(self, value=None, raw=None):
        path = self.agents_path()
        if value is None and raw is None:
            return json.loads(path.read_text(encoding="utf-8"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw if raw is not None else json.dumps(value, indent=2), encoding="utf-8")

    def seed_agents(self, value):
        path = self.seed / "agents.settings.json"
        if value is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps(value), encoding="utf-8")

    def test_fresh_volume_gets_the_limit_and_version(self):
        self.boot()
        raw = self.agents_path().read_text(encoding="utf-8")
        self.assertFalse(raw.startswith("﻿"))
        self.assertEqual(json.loads(raw), {"version": 1, "maxConcurrent": 2})   # strict JSON, as pi-web parses it
        self.assertNotIn("builtInEnabled", raw)
        self.assertEqual(self.state()["lists"]["agents-settings"], [{"key": "maxConcurrent", "value": 2}])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.agents_path().stat().st_mode), 0o600)

    def test_live_upgrade_keeps_the_ui_switch_the_owners(self):
        # The live volume: the seed ran before (a state file without this list), and pi-web's own setter wrote the file.
        self.seed_agents(None)
        self.boot()
        self.assertFalse(self.agents_path().exists())
        self.agents(raw='{\n  "version": 1,\n  "builtInEnabled": true\n}')
        self.seed_agents({"maxConcurrent": 2})
        self.boot()
        self.assertEqual(self.agents(), {"version": 1, "builtInEnabled": True, "maxConcurrent": 2})
        st = self.state()
        self.assertEqual(st["lists"]["agents-settings"], [{"key": "maxConcurrent", "value": 2}])
        self.assertNotIn("builtInEnabled", json.dumps(st))
        # the owner switches it off in the UI: the seed never turns it back on
        a = self.agents(); a["builtInEnabled"] = False; self.agents(a)
        self.boot()
        self.assertIs(self.agents()["builtInEnabled"], False)

    def test_unknown_keys_and_key_order_kept(self):
        self.agents({"version": 1, "disabledBuiltIns": ["plan"], "builtInEnabled": True})
        self.boot()
        self.assertEqual(list(self.agents()), ["version", "disabledBuiltIns", "builtInEnabled", "maxConcurrent"])
        self.assertEqual(self.agents()["disabledBuiltIns"], ["plan"])

    def test_missing_version_is_written_as_1(self):
        self.agents({"builtInEnabled": True})
        self.boot()
        self.assertEqual(self.agents(), {"version": 1, "builtInEnabled": True, "maxConcurrent": 2})

    def test_managed_value_upgraded_when_the_seed_changes(self):
        self.boot()
        self.seed_agents({"maxConcurrent": 3})
        self.boot()
        self.assertEqual(self.agents()["maxConcurrent"], 3)
        self.seed_agents({})
        self.boot()                                          # the seed drops its key: it goes
        self.assertEqual(self.agents(), {"version": 1})

    def test_model_or_owner_edit_kept_and_logged(self):
        self.boot()
        a = self.agents(); a["maxConcurrent"] = 17; self.agents(a)   # e.g. the model, through its write tool
        self.seed_agents({"maxConcurrent": 3})
        r = self.boot()
        self.assertEqual(self.agents()["maxConcurrent"], 17)
        self.assertEqual(self.state()["lists"]["agents-settings"], [])
        lines = owner_notes(r.stdout)
        self.assertTrue(any("agents/settings.json" in l and "maxConcurrent" in l and "differs" in l for l in lines),
                        r.stdout + r.stderr)
        self.assertFalse(any("17" in l for l in lines), lines)

    def test_owner_removal_sticks_and_is_logged(self):
        self.boot()
        a = self.agents(); del a["maxConcurrent"]; self.agents(a)
        r = self.boot()
        self.assertNotIn("maxConcurrent", self.agents())
        self.assertTrue(any("maxConcurrent" in l and "removed" in l for l in owner_notes(r.stdout)), r.stdout)
        self.assertEqual(self.state()["removed"]["agents-settings"], ["maxConcurrent"])

    def test_missing_or_empty_file_restores_the_limit(self):
        for how in ("delete", "empty"):
            with self.subTest(how=how):
                self.tearDown(); self.setUp()
                self.boot()
                path = self.agents_path()
                path.unlink() if how == "delete" else path.write_text("", encoding="utf-8")
                self.boot()
                self.assertEqual(self.agents(), {"version": 1, "maxConcurrent": 2})
                self.assertEqual(self.state()["removed"]["agents-settings"], [])

    def assert_untouched(self, raw, why):
        self.boot()                                          # managed maxConcurrent recorded
        self.agents(raw=raw)
        before = self.agents_path().read_bytes()
        r = self.boot()                                      # never stops the pod: pi-web already reads it as "off"
        self.assertEqual(self.agents_path().read_bytes(), before)
        out = r.stdout + r.stderr
        self.assertIn("agents/settings.json", out)
        self.assertIn("left untouched", out)
        self.assertIn(why, out)
        self.assertNotIn("SECRET-MARK", out)
        self.assertNotIn("pending", self.state())                # the boot completed: every other file was seeded
        # ownership is not lost while the file is unreadable: once repaired, the seed's key is still the seed's
        self.assertEqual(self.state()["lists"]["agents-settings"], [{"key": "maxConcurrent", "value": 2}])

    def test_version_other_than_1_left_untouched(self):
        self.assert_untouched('{"version": 2, "builtInEnabled": true, "x": "SECRET-MARK"}', "version")

    def test_unparseable_file_left_untouched(self):
        for raw in ('{"builtInEnabled": true, "x": "SECRET-MARK",}',     # trailing comma: pi-web's JSON.parse fails
                    '﻿{"version": 1, "x": "SECRET-MARK"}',           # a BOM fails it too
                    '// SECRET-MARK\n{"version": 1}',
                    '{"x": SECRET-MARK}'):
            with self.subTest(raw=raw[:12]):
                self.tearDown(); self.setUp()
                self.assert_untouched(raw, "not valid JSON")

    def test_non_object_left_untouched(self):
        self.assert_untouched('["SECRET-MARK"]', "not a JSON object")

    def test_repaired_file_is_managed_again(self):
        self.boot()
        self.agents(raw='{"version": 1, "maxConcurrent": 2,}')
        self.boot()
        self.agents({"version": 1, "maxConcurrent": 2, "builtInEnabled": True})
        self.seed_agents({"maxConcurrent": 3})
        self.boot()
        self.assertEqual(self.agents(), {"version": 1, "maxConcurrent": 3, "builtInEnabled": True})

    def test_no_file_without_seed_defaults(self):
        self.seed_agents(None)
        self.boot()
        self.assertFalse((self.agent / "agents").exists())

    def test_global_agents_md_seeded_managed_and_owner_wins(self):
        # The delegation guidance (ADR 0048): one managed file. The seed upgrades it only while it still holds the text
        # the seed wrote; an owner's edit is kept (logged by name), and a deleted file stays deleted.
        md = self.agent / "AGENTS.md"
        self.boot()
        self.assertEqual(md.read_text(encoding="utf-8"), (self.seed / "agents.global.md").read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(md.stat().st_mode), 0o600)
        self.assertEqual([e["key"] for e in self.state()["lists"]["agents-md"]], ["AGENTS.md"])
        (self.seed / "agents.global.md").write_text("# v2\n", encoding="utf-8")
        self.boot()
        self.assertEqual(md.read_text(encoding="utf-8"), "# v2\n")               # still the seed's: upgraded
        md.write_text("# mine\nSECRET-MARK\n", encoding="utf-8")
        (self.seed / "agents.global.md").write_text("# v3\n", encoding="utf-8")
        r = self.boot()
        self.assertEqual(md.read_text(encoding="utf-8"), "# mine\nSECRET-MARK\n")  # the owner's: kept
        self.assertTrue(any('"AGENTS.md"' in l and "differs" in l for l in owner_notes(r.stdout)), r.stdout)
        self.assertNotIn("SECRET-MARK", r.stdout + r.stderr)
        # Deleting a file that was already the owner's returns to the seed's text, as for a key (only deleting the
        # seed's own file sticks: the next test).
        md.unlink()
        self.boot()
        self.assertEqual(md.read_text(encoding="utf-8"), "# v3\n")

    def test_global_agents_md_deleted_after_seeding_stays_deleted(self):
        md = self.agent / "AGENTS.md"
        self.boot()
        md.unlink()
        r = self.boot()
        self.assertFalse(md.exists())
        self.assertTrue(any('"AGENTS.md"' in l and "removed" in l for l in owner_notes(r.stdout)), r.stdout)

    def test_global_agents_md_present_before_the_seed_is_the_owners(self):
        md = self.agent / "AGENTS.md"
        self.agent.mkdir(parents=True, exist_ok=True)
        md.write_text("# the owner's own instructions\n", encoding="utf-8")
        self.boot()
        self.assertEqual(md.read_text(encoding="utf-8"), "# the owner's own instructions\n")
        self.assertEqual(self.state()["lists"]["agents-md"], [])

    def test_global_agents_md_adopted_when_state_is_lost(self):
        md = self.agent / "AGENTS.md"
        self.boot()
        (self.agent / "pi-web-seed-state.json").unlink()
        self.boot()                                       # equal to the seed's text: the seed's again
        (self.seed / "agents.global.md").write_text("# v2\n", encoding="utf-8")
        self.boot()
        self.assertEqual(md.read_text(encoding="utf-8"), "# v2\n")

    def test_crash_points_converge_for_global_agents_md(self):
        for boundary in ("pending", "agents"):
            with self.subTest(boundary=boundary):
                self.tearDown(); self.setUp()
                self.boot()
                (self.seed / "agents.global.md").write_text("# v2\n", encoding="utf-8")
                self.crash_after(boundary)
                self.boot()
                self.assertEqual((self.agent / "AGENTS.md").read_text(encoding="utf-8"), "# v2\n")
                self.assertEqual(self.state()["lists"]["agents-md"], [{"key": "AGENTS.md", "value": "# v2\n"}])
                self.assertNotIn("pending", self.state())

    def test_global_agents_md_rollback_removes_only_the_seeds_file(self):
        md = self.agent / "AGENTS.md"
        self.boot()
        (self.seed / "agents.global.md").unlink()
        self.boot()                                       # the seed drops its file: the copy it wrote goes
        self.assertFalse(md.exists())
        md.write_text("# mine\n", encoding="utf-8")
        self.boot()                                       # an owner's file is never removed
        self.assertEqual(md.read_text(encoding="utf-8"), "# mine\n")

    def test_no_global_agents_md_without_seed_file(self):
        (self.seed / "agents.global.md").unlink()
        self.boot()
        self.assertFalse((self.agent / "AGENTS.md").exists())

    def test_crash_points_converge_for_agents_settings(self):
        for boundary in ("pending", "settings", "config", "agents"):
            with self.subTest(boundary=boundary):
                self.tearDown(); self.setUp()
                self.boot()
                self.seed_agents({"maxConcurrent": 4})
                self.crash_after(boundary)
                self.boot()
                self.assertEqual(self.agents(), {"version": 1, "maxConcurrent": 4})
                self.assertEqual(self.state()["lists"]["agents-settings"], [{"key": "maxConcurrent", "value": 4}])
                self.assertNotIn("pending", self.state())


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
        # The Anthropic SDK appends /v1/messages itself: the Claude provider names the router's origin.
        self.assertEqual(self.p["llm-router-codex"]["baseUrl"], "https://router.chifor.me/v1")
        self.assertEqual(self.p["llm-router-local"]["baseUrl"], "https://router.chifor.me/v1")
        self.assertEqual(self.p["llm-router-claude"]["baseUrl"], "https://router.chifor.me")
        self.assertEqual(self.p["llm-router-codex"]["api"], "openai-responses")
        self.assertEqual(self.p["llm-router-claude"]["api"], "anthropic-messages")
        self.assertEqual(self.p["llm-router-local"]["api"], "openai-completions")

    def test_claude_provider_is_native_messages(self):
        # Claude through llm-router's native Messages endpoint on pool-claude (conversation placement), shaped
        # by the mounted extension (ADR 0047). Claude Code seats take text only, no temperature, no tool or
        # system cache hints and no client betas; effort travels as output_config.effort, which Pi sends only
        # with forceAdaptiveThinking. The router has no effort levels for haiku.
        c = self.p["llm-router-claude"]
        self.assertEqual(c["headers"], {"X-Router-Route": "pool-claude"})
        self.assertTrue(c["authHeader"])
        self.assertEqual(c["compat"], {
            "supportsEagerToolInputStreaming": False, "supportsLongCacheRetention": False,
            "supportsCacheControlOnTools": False, "supportsTemperature": False, "supportsStrictTools": False,
            "sendSessionAffinityHeaders": False, "forceAdaptiveThinking": True})
        models = {m["id"]: m for m in c["models"]}
        self.assertEqual(set(models), {"opus", "sonnet", "haiku", "fable"})
        for mid, m in models.items():
            self.assertEqual(m["input"], ["text"], mid)
            if mid == "haiku":
                self.assertFalse(m["reasoning"])
                self.assertNotIn("thinkingLevelMap", m)
            else:
                self.assertTrue(m["reasoning"], mid)
                self.assertEqual(m["thinkingLevelMap"], {"off": None, "minimal": "low"}, mid)

    def test_defaults_list_extension_path(self):
        d = json.loads((SEED_DIR / "settings.defaults.json").read_text(encoding="utf-8"))
        self.assertEqual(d["extensions"], ["/etc/pi-web/extensions/router-claude-messages.js"])

    def test_defaults_pin_packages_exactly(self):
        # Exact versions: Pi does not re-check an exact pin, so an upgrade is a reviewed change to this file (ADR 0047).
        d = json.loads((SEED_DIR / "settings.defaults.json").read_text(encoding="utf-8"))
        self.assertEqual(d["packages"], ["npm:pi-subagents@0.90.0", "npm:@narumitw/pi-plan-mode@0.66.0",
                                         "npm:@juicesharp/rpiv-todo@2.16.0"])
        for source in d["packages"]:
            self.assertRegex(source, r"^npm:(@[a-z0-9-]+/)?[a-z0-9.-]+@\d+\.\d+\.\d+$")

    def test_external_runner_agents_disabled(self):
        # pi-subagents' agents that run other CLIs (they would bypass llm-router) and the two that need pi-web-access.
        d = json.loads((SEED_DIR / "settings.defaults.json").read_text(encoding="utf-8"))
        self.assertEqual(d["subagents"], {"agentOverrides": {name: {"disabled": True} for name in EXTERNAL_AGENTS}})

    def test_subagent_config_restrictions(self):
        # ADR 0047, hardened by ADR 0048: pi-subagents declares only its loader (`subagents_enable`) until a request asks
        # for it; no agent authoring or enabling, no panes, no durable schedules, no nesting, a session spawn budget.
        # Missions stay on (ADR 0048 records why). These keys fail closed on a typo: the pre-merge gate and the
        # runbook's upgrade checks run pi-subagents' own validator over this file.
        c = json.loads((SEED_DIR / "subagent.config.json").read_text(encoding="utf-8"))
        self.assertEqual(c, {
            "toolActivation": "dynamic",
            "disabledFeatures": ["external-machines", "session-sharing", "agent-management", "panes"],
            "scheduledRuns": {"enabled": False},
            "maxSubagentDepth": 1,
            "maxSubagentSpawnsPerSession": 32,
            "globalConcurrencyLimit": 4,
            "maxActiveAsyncRunsPerSession": 2,
        })

    def test_delegation_guidance(self):
        # Without it, Claude Haiku called subagents_enable on a plain "use a subagent" request 2 times out of 2 (the
        # loader's own snippet invites it), which declares pi-subagents' full tool set for the rest of the session; with
        # it, 1 out of 1 went straight to Agent (pre-merge gate, ADR 0048).
        g = (SEED_DIR / "agents.global.md").read_text(encoding="utf-8")
        self.assertIn("`Agent`", g)
        self.assertIn("`subagents_enable` only when the user asks for pi-subagents", g)
        for name in ("scout", "worker", "reviewer", "oracle", "delegate"):
            self.assertIn(f"`{name}`", g)

    def test_agents_settings_seed_is_the_limit_only(self):
        # pi-web's built-in Agent tool (ADR 0048): the seed sets only the per-parent limit. `builtInEnabled` stays the
        # owner's switch in Settings > Agents, so a reset volume falls back to pi-web's default (off), never to ours.
        a = json.loads((SEED_DIR / "agents.settings.json").read_text(encoding="utf-8"))
        self.assertEqual(a, {"maxConcurrent": 2})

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
