"""scripts/llm-router/claude-native-config.py: the recorded, idempotent changes to llm-router's live plugin settings
for Claude over native Messages (plan 2026-12-12-claude-native-messages, rulings R2 and R6).

The router's provider and pool settings are stored in its database and edited through
PATCH /admin/v1/plugins/<id>/config, which REPLACES the plugin's values and needs the current revision in If-Match.
So the script reads the effective values, changes only its own keys, keeps every other key, sends nothing in a
dry run or when nothing changes, and verifies the result. Rollback needs keys REMOVED, not reset: an older router
image refuses keys it does not know.

Run: python -m unittest scripts.tests.test_llm_router_claude_native_config -v
"""
import importlib.util
import io
import json
import socket
import subprocess
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "llm-router" / "claude-native-config.py"


def load():
    spec = importlib.util.spec_from_file_location("claude_native_config", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


POOLS = {"pools": [
    {"name": "pool-codex", "providers": ["codex"], "models": {"codex": "*"}, "native": ["codex-responses"],
     "placement": "conversation", "timeoutMs": 300000, "idleTimeoutMs": 600000, "maxAttempts": 2},
    {"name": "pool-claude", "providers": ["claude"], "models": {"claude": "*"}, "fallbacks": [], "maxAttempts": 2},
]}
CLAUDE = {"warmSessions": False, "warmIdleMs": 300000, "transport": "sdk-resume", "maxRunning": 8}


class FakeRouter:
    """In-memory /admin/v1/plugins/<id>/config with revisions, plus /admin/v1/config for the synced routes."""

    def __init__(self, values, sync=True):
        self.values = {k: json.loads(json.dumps(v)) for k, v in values.items()}
        self.rev = {k: 1 for k in values}
        self.patches = []
        self.sync = sync
        self.token_seen = []
        self.source = {k: "plugin" for k in values}
        # The router returns schema-normalized values: a key's default when it is not stored (kernel/settings.ts).
        self.defaults = {"provider-claude": {"clientHints": "refuse"}}
        self.missing_route = False
        self.drop_gets_after_patch = False
        self.drop_patch = False  # accept and apply the PATCH, then cut the connection before replying
        self.truncate_gets_after_patch = False  # a GET reply that promises more bytes than it sends

    def revision(self, pid):
        return f"{self.rev[pid]:064x}"

    def routes(self):
        out = []
        for p in self.values.get("smart-pools", {}).get("pools", []):
            if self.missing_route and p["name"] == "pool-claude":
                continue
            if not self.sync:
                p = {k: v for k, v in p.items() if k not in ("placement", "anthropicMessages")}
            r = {"alias": p["name"], "managedBy": "smart-pools"}
            for k in ("placement", "anthropicMessages", "timeoutMs", "idleTimeoutMs"):
                if k in p:
                    r[k] = p[k]
            out.append(r)
        return out

    def serve(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, obj, etag=None):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                if etag:
                    self.send_header("etag", f'"{etag}"')
                self.end_headers()
                self.wfile.write(data)

            def pid(self):
                parts = self.path.split("/")
                return parts[4] if len(parts) > 5 and parts[5] == "config" else None

            def do_GET(self):
                fake.token_seen.append(self.headers.get("authorization"))
                if fake.drop_gets_after_patch and fake.patches:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)  # the client sees a reset/EOF, no HTTP reply
                    return
                if self.path == "/admin/v1/config":
                    return self.reply(200, {"revision": 7, "accounts": [], "capture": {}, "policies": fake.routes()})
                if fake.truncate_gets_after_patch and fake.patches:
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", "500")
                    self.end_headers()
                    self.wfile.write(b'{"id":"smart')
                    self.close_connection = True
                    return
                pid = self.pid()
                if pid not in fake.values:
                    return self.reply(404, {"error": {"code": "NOT_FOUND"}})
                defaults = fake.defaults.get(pid, {})
                values = {**defaults, **fake.values[pid]}
                self.reply(200, {"id": pid, "revision": fake.revision(pid), "values": values, "defaults": defaults,
                                 "active": values, "source": fake.source[pid], "mode": "live"},
                           fake.revision(pid))

            def do_PATCH(self):
                pid = self.pid()
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                if self.headers.get("if-match", "").strip('"') != fake.revision(pid):
                    return self.reply(409, {"error": {"code": "REVISION_CONFLICT"}})
                if fake.source[pid] == "deployment":
                    return self.reply(409, {"error": {"code": "PLUGIN_CONFIG_MANAGED"}})
                fake.patches.append((pid, body))
                fake.values[pid] = body["values"]
                fake.rev[pid] += 1
                if fake.drop_patch:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.reply(200, {"id": pid, "revision": fake.revision(pid), "values": body["values"]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ClaudeNativeConfig(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.fake = FakeRouter({"smart-pools": POOLS, "provider-claude": CLAUDE})
        self.base = self.fake.serve()

    def tearDown(self):
        self.fake.close()

    def run_script(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.mod.main([*args, "--base-url", self.base, "--token", "fixture-token", "--sync-timeout", "2"])
        return code, out.getvalue()

    def pool(self):
        return next(p for p in self.fake.values["smart-pools"]["pools"] if p["name"] == "pool-claude")

    def test_dry_run_sends_nothing(self):
        code, out = self.run_script("placement")
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.patches, [])
        self.assertIn("DRY RUN", out)
        self.assertIn("placement", out)

    def test_placement_sets_only_its_keys_and_keeps_the_rest(self):
        code, _ = self.run_script("placement", "--execute")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.fake.patches), 1)
        p = self.pool()
        self.assertEqual((p["placement"], p["timeoutMs"], p["idleTimeoutMs"]), ("conversation", 300000, 600000))
        self.assertEqual(p["maxAttempts"], 2)
        self.assertEqual(self.fake.values["smart-pools"]["pools"][0], POOLS["pools"][0])

    def test_idempotent(self):
        self.run_script("placement", "--execute")
        code, out = self.run_script("placement", "--execute")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.fake.patches), 1)
        self.assertIn("no change", out)

    def test_client_hints_keeps_transport_and_concurrency(self):
        code, _ = self.run_script("client-hints", "drop", "--execute")
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.values["provider-claude"], {**CLAUDE, "clientHints": "drop"})

    def test_client_hints_remove_deletes_the_key(self):
        self.run_script("client-hints", "drop", "--execute")
        code, _ = self.run_script("client-hints", "remove", "--execute")
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.values["provider-claude"], CLAUDE)

    def test_declare_and_undeclare(self):
        self.run_script("declare", "--execute")
        self.assertTrue(self.pool()["anthropicMessages"])
        self.run_script("undeclare", "--execute")
        self.assertNotIn("anthropicMessages", self.pool())

    def test_unplace_removes_placement_and_timeouts(self):
        self.run_script("placement", "--execute")
        self.run_script("unplace", "--execute")
        p = self.pool()
        for k in ("placement", "timeoutMs", "idleTimeoutMs"):
            self.assertNotIn(k, p)

    def test_unsynced_route_fails_verification(self):
        self.fake.sync = False
        code, out = self.run_script("placement", "--execute")
        self.assertNotEqual(code, 0)
        self.assertIn("route", out.lower())

    def test_missing_pool_is_an_error_without_patch(self):
        self.fake.values["smart-pools"] = {"pools": [POOLS["pools"][0]]}
        code, out = self.run_script("placement", "--execute")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.fake.patches, [])
        self.assertIn("pool-claude", out)

    def test_deployment_owned_settings_refused_without_patch(self):
        # Settings set by ROUTER_PLUGIN_CONFIG are the deployment's; editing them here would be reverted and the
        # router refuses it. The script says so before sending anything.
        self.fake.source["provider-claude"] = "deployment"
        code, out = self.run_script("client-hints", "drop", "--execute")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.fake.patches, [])
        self.assertIn("deployment", out)

    def test_revision_conflict_is_reported_not_retried(self):
        # A concurrent edit between the read and the write: the revision moves after the first GET.
        orig = self.fake.revision
        calls = {"n": 0}
        def bumping(pid, _orig=orig):
            calls["n"] += 1
            return _orig(pid) if calls["n"] == 1 else f"{999:064x}"
        self.fake.revision = bumping
        code, out = self.run_script("placement", "--execute")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.fake.patches, [])
        self.assertIn("409", out)

    def test_unsynced_route_fails_even_when_settings_already_match(self):
        # A first run saved the settings but the route never synced: a rerun must not report success.
        self.fake.sync = False
        self.run_script("placement", "--execute")
        code, out = self.run_script("placement", "--execute")
        self.assertNotEqual(code, 0)
        self.assertIn("route", out.lower())

    def test_missing_route_is_not_a_successful_reverse(self):
        self.fake.missing_route = True
        code, out = self.run_script("unplace", "--execute")
        self.assertNotEqual(code, 0)
        self.assertIn("pool-claude", out)

    def test_client_hints_remove_verifies_against_default(self):
        # The router shows clientHints "refuse" (its default) once the key is gone: removal is still verified. A rerun
        # sends the removal again: the view cannot tell a stored default from an absent key (reviewer bots, #2309).
        self.run_script("client-hints", "drop", "--execute")
        code, out = self.run_script("client-hints", "remove", "--execute")
        self.assertEqual(code, 0, out)
        self.assertNotIn("clientHints", self.fake.values["provider-claude"])
        n = len(self.fake.patches)
        code, out = self.run_script("client-hints", "remove", "--execute")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.fake.patches), n + 1)
        self.assertNotIn("clientHints", self.fake.patches[-1][1]["values"])

    def test_removals_clear_an_explicitly_stored_default(self):
        # Another client stored the default explicitly: the view shows the same value as for an absent key, so the
        # removal must still be sent, or an older router keeps refusing the stored key.
        for op, plugin, check in (
            (("client-hints", "remove"), "provider-claude", lambda: self.fake.values["provider-claude"]),
            (("client-hints", "refuse"), "provider-claude", lambda: self.fake.values["provider-claude"]),
            (("undeclare",), "smart-pools", lambda: self.pool()),
        ):
            with self.subTest(op=op):
                self.fake.values["provider-claude"]["clientHints"] = "refuse"
                self.pool()["anthropicMessages"] = False
                code, out = self.run_script(*op, "--execute")
                self.assertEqual(code, 0, out)
                key = "anthropicMessages" if plugin == "smart-pools" else "clientHints"
                self.assertNotIn(key, check())
                self.fake.values["provider-claude"].pop("clientHints", None)
                self.pool().pop("anthropicMessages", None)

    def test_removal_dry_run_says_it_is_always_sent(self):
        code, out = self.run_script("client-hints", "remove")
        self.assertEqual(code, 0, out)
        self.assertIn("DRY RUN", out)
        self.assertEqual(self.fake.patches, [])

    def test_refuse_is_stored_as_absence(self):
        # refuse is the default: storing it as the key's absence keeps the stored settings loadable by an older router.
        self.run_script("client-hints", "drop", "--execute")
        code, _ = self.run_script("client-hints", "refuse", "--execute")
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.values["provider-claude"], CLAUDE)

    def test_defaults_shown_by_the_router_are_not_written_back(self):
        # GET shows clientHints "refuse" without it being stored; an unrelated write must not persist it.
        code, _ = self.run_script("client-hints", "drop", "--execute")
        self.assertEqual(code, 0)
        self.run_script("client-hints", "remove", "--execute")
        sent = self.fake.patches[-1][1]["values"]
        self.assertNotIn("clientHints", sent)

    def test_network_error_after_a_saved_patch_keeps_the_saved_line(self):
        # The PATCH succeeded, then the read-back dies at the socket: no traceback, the saved line, a non-zero exit.
        self.fake.drop_gets_after_patch = True
        code, out = self.run_script("declare", "--execute")
        self.assertEqual(code, 1, out)
        self.assertEqual(len(self.fake.patches), 1)
        self.assertIn("settings saved", out)
        self.assertIn("FAILED:", out)
        self.assertLess(out.index("settings saved"), out.index("FAILED:"))
        self.assertNotIn("fixture-token", out)

    def test_network_error_on_the_patch_says_the_outcome_is_unknown(self):
        self.fake.drop_patch = True
        code, out = self.run_script("declare", "--execute")
        self.assertEqual(code, 1, out)
        self.assertEqual(len(self.fake.patches), 1)
        self.assertIn("FAILED:", out)
        self.assertIn("unknown", out)
        self.assertNotIn("settings saved", out)

    def test_truncated_reply_after_a_saved_patch_is_a_clean_failure(self):
        # http.client.IncompleteRead is neither OSError nor ValueError.
        self.fake.truncate_gets_after_patch = True
        code, out = self.run_script("declare", "--execute")
        self.assertEqual(code, 1, out)
        self.assertIn("settings saved", out)
        self.assertIn("FAILED:", out)
        self.assertLess(out.index("settings saved"), out.index("FAILED:"))

    def test_bad_base_url_is_not_blamed_on_the_router(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.mod.main(["declare", "--base-url", "router.invalid", "--token", "fixture-token"])
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("FAILED:", out.getvalue())
        self.assertNotIn("unreadable reply", out.getvalue())
        self.assertIn("--base-url", out.getvalue())

    def test_empty_admin_token_is_a_clean_failure(self):
        real = self.mod.subprocess.run
        self.mod.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="", stderr="")
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                code = self.mod.main(["declare", "--base-url", self.base])
        finally:
            self.mod.subprocess.run = real
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("empty admin token", out.getvalue())
        self.assertEqual(self.fake.patches, [])

    def test_network_error_before_any_patch_is_a_clean_failure(self):
        self.fake.close()
        code, out = self.run_script("client-hints", "drop", "--execute")
        self.assertEqual(code, 1, out)
        self.assertIn("FAILED:", out)
        self.assertNotIn("settings saved", out)
        self.fake = FakeRouter({"smart-pools": POOLS, "provider-claude": CLAUDE})
        self.base = self.fake.serve()

    def test_kubectl_errors_are_clean_failures(self):
        real = self.mod.subprocess.run
        for exc in (FileNotFoundError("kubectl"), subprocess.CalledProcessError(1, ["kubectl"], stderr="denied")):
            with self.subTest(exc=type(exc).__name__):
                def boom(*a, **k):
                    raise exc
                self.mod.subprocess.run = boom
                try:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        code = self.mod.main(["declare", "--base-url", self.base])
                finally:
                    self.mod.subprocess.run = real
                self.assertEqual(code, 1, out.getvalue())
                self.assertIn("FAILED:", out.getvalue())
                self.assertIn("kubectl", out.getvalue())
                self.assertEqual(self.fake.patches, [])

    def test_non_json_reply_is_a_clean_failure(self):
        mod = self.mod
        orig = mod.urllib.request.urlopen
        class R:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s): return b"<html>bad gateway</html>"
        mod.urllib.request.urlopen = lambda *a, **k: R()
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                code = mod.main(["declare", "--base-url", self.base, "--token", "fixture-token"])
        finally:
            mod.urllib.request.urlopen = orig
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("FAILED:", out.getvalue())

    def test_token_never_printed(self):
        _, out = self.run_script("client-hints", "drop", "--execute")
        self.assertNotIn("fixture-token", out)
        self.assertIn("Bearer fixture-token", self.fake.token_seen)


if __name__ == "__main__":
    unittest.main()
