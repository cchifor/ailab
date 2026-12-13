"""pi-web's Pi extension for Claude through llm-router's native Messages endpoint
(kubernetes/apps/apps/pi-web/seed/extensions/router-claude-messages.js).

The router serves Claude on Claude Code seats, which take Pi's Messages requests only without the
anthropic-beta header, without cache hints on system blocks and tool definitions, and without a top-level
`thinking` (effort goes through output_config.effort) or `metadata`. Message-level cache hints must stay:
they are what caches the history between turns. The extension sends the Pi session id as `thread-id`, the
router's conversation key for `placement: conversation`. It must not touch any other provider.
Design: docs/superpowers/specs/2026-12-12-claude-native-messages-design.md (W2).

Run: python -m unittest scripts.tests.test_pi_web_extension -v   (needs node on PATH; skipped otherwise)
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXTENSION = ROOT / "kubernetes" / "apps" / "apps" / "pi-web" / "seed" / "extensions" / "router-claude-messages.js"
HARNESS = Path(__file__).resolve().parent / "pi_web_extension_harness.mjs"
NODE = shutil.which("node")
HINT = {"type": "ephemeral"}


def run(case):
    r = subprocess.run([NODE, str(HARNESS), str(EXTENSION)], input=json.dumps(case),
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise AssertionError(f"harness failed: {r.stderr[-2000:]}")
    return json.loads(r.stdout)


def full_payload():
    return {
        "model": "sonnet",
        "max_tokens": 32000,
        "stream": True,
        "betas": ["interleaved-thinking-2025-05-14", "fine-grained-tool-streaming-2025-05-14"],
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": "medium"},
        "metadata": {"user_id": "someone"},
        "system": [{"type": "text", "text": "system prompt", "cache_control": HINT}],
        "tools": [
            {"name": "read", "description": "Read", "input_schema": {"type": "object"}},
            {"name": "bash", "description": "Bash", "input_schema": {"type": "object"}, "cache_control": HINT},
        ],
        "messages": [
            {"role": "user", "content": "do it"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "", "signature": "opaque-signature"},
                {"type": "tool_use", "id": "call-1", "name": "bash", "input": {"cache_control": "tool-data"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call-1",
                 "content": [{"type": "text", "text": "ok", "cache_control": HINT}]},
                {"type": "text", "text": "next", "cache_control": HINT},
            ]},
        ],
    }


@unittest.skipUnless(NODE, "node is not on PATH")
class RouterMessagesPayload(unittest.TestCase):
    def test_strips_system_and_tool_hints_keeps_newest_message_hint(self):
        # Claude Code puts 2 breakpoints on its system blocks and Anthropic allows 4: the newest message hint is kept
        # (Pi's one, on the last user block), older ones are removed, so a Pi change cannot overflow the budget.
        out = run({"op": "payload", "payload": full_payload()})["out"]
        self.assertNotIn("cache_control", out["system"][0])
        self.assertTrue(all("cache_control" not in t for t in out["tools"]))
        last = out["messages"][2]["content"]
        self.assertNotIn("cache_control", last[0]["content"][0])
        self.assertEqual(last[1]["cache_control"], HINT)
        self.assertEqual(out["messages"][1]["content"][1]["input"], {"cache_control": "tool-data"})

    def test_only_one_message_hint_survives_any_history(self):
        payload = {"model": "sonnet", "max_tokens": 10, "messages": [
            {"role": "user", "content": [{"type": "text", "text": "a", "cache_control": HINT}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "c", "name": "bash",
                                               "input": {"cache_control": "data"}, "cache_control": HINT}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c", "cache_control": HINT,
                                          "content": [{"type": "text", "text": "ok", "cache_control": HINT}]}]},
            {"role": "assistant", "content": "plain"},
        ]}
        out = run({"op": "payload", "payload": payload})["out"]
        hints = json.dumps(out).count('"cache_control": {')
        self.assertEqual(hints, 1)
        # a tool result's own hint marks its end: newer than the one inside its content
        self.assertEqual(out["messages"][2]["content"][0]["cache_control"], HINT)
        self.assertEqual(out["messages"][1]["content"][0]["input"], {"cache_control": "data"})
        self.assertEqual(out["messages"][3], {"role": "assistant", "content": "plain"})

    def test_kept_hint_is_a_plain_ephemeral_hint(self):
        # Anthropic rejects a 1h-TTL breakpoint after a 5m one, and Claude Code's system breakpoints come first.
        payload = {"model": "sonnet", "max_tokens": 10, "messages": [
            {"role": "user", "content": [{"type": "text", "text": "a",
                                          "cache_control": {"type": "ephemeral", "ttl": "1h", "extra": 1}}]},
        ]}
        out = run({"op": "payload", "payload": payload})["out"]
        self.assertEqual(out["messages"][0]["content"][0]["cache_control"], {"type": "ephemeral"})

    def test_null_hint_does_not_take_the_kept_slot(self):
        payload = {"model": "sonnet", "max_tokens": 10, "messages": [
            {"role": "user", "content": [{"type": "text", "text": "old", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]},
            {"role": "assistant", "content": "plain"},
            {"role": "user", "content": [{"type": "text", "text": "new", "cache_control": None},
                                         {"type": "tool_result", "tool_use_id": "c", "content": [
                                             {"type": "text", "text": "x", "cache_control": None}]}]},
        ]}
        out = run({"op": "payload", "payload": payload})["out"]
        self.assertEqual(out["messages"][0]["content"][0]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", out["messages"][2]["content"][0])
        self.assertNotIn("cache_control", out["messages"][2]["content"][1]["content"][0])

    def test_input_payload_is_not_modified(self):
        payload = {"model": "sonnet", "max_tokens": 10, "betas": ["x"], "messages": [
            {"role": "user", "content": [{"type": "text", "text": "a", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
                                         {"type": "text", "text": "b", "cache_control": None}]},
        ]}
        before = json.dumps(payload, sort_keys=True)
        r = run({"op": "payload", "payload": payload})
        # The harness reports the JS input object as it is AFTER the call (the Python dict never reaches node).
        self.assertTrue(r["inputUnchanged"])
        self.assertEqual(json.dumps(r["input"], sort_keys=True), before)
        self.assertNotEqual(json.dumps(r["out"], sort_keys=True), before)

    def test_malformed_hint_is_not_a_hint(self):
        # Only an object whose type is "ephemeral" is a hint; anything else is removed and leaves the slot to a real one.
        payload = {"model": "sonnet", "max_tokens": 10, "messages": [
            {"role": "user", "content": [{"type": "text", "text": "old", "cache_control": {"type": "ephemeral"}}]},
            {"role": "assistant", "content": "plain"},
            {"role": "user", "content": [{"type": "text", "text": "a", "cache_control": {}},
                                         {"type": "text", "text": "b", "cache_control": "x"},
                                         {"type": "text", "text": "c", "cache_control": {"type": "persistent"}}]},
        ]}
        out = run({"op": "payload", "payload": payload})["out"]
        self.assertEqual(out["messages"][0]["content"][0]["cache_control"], {"type": "ephemeral"})
        for block in out["messages"][2]["content"]:
            self.assertNotIn("cache_control", block)

    def test_deletes_betas_thinking_metadata_only(self):
        payload = full_payload()
        out = run({"op": "payload", "payload": payload})["out"]
        for key in ("betas", "thinking", "metadata"):
            self.assertNotIn(key, out)
        skip = ("betas", "thinking", "metadata", "system", "tools", "messages")
        expected = {k: v for k, v in payload.items() if k not in skip}
        self.assertEqual({k: v for k, v in out.items() if k not in ("system", "tools", "messages")}, expected)
        self.assertEqual(out["messages"][:2], payload["messages"][:2])
        self.assertEqual(out["output_config"], {"effort": "medium"})
        self.assertEqual(out["messages"][1]["content"][0], {"type": "thinking", "thinking": "", "signature": "opaque-signature"})
        self.assertEqual([t["name"] for t in out["tools"]], ["read", "bash"])

    def test_input_not_mutated(self):
        self.assertTrue(run({"op": "payload", "payload": full_payload()})["inputUnchanged"])

    def test_string_system_and_no_tools_pass_through(self):
        payload = {"model": "haiku", "max_tokens": 100, "system": "plain", "messages": [{"role": "user", "content": "hi"}]}
        self.assertEqual(run({"op": "payload", "payload": payload})["out"], payload)


@unittest.skipUnless(NODE, "node is not on PATH")
class RouterMessagesHeaders(unittest.TestCase):
    def test_headers_drop_beta_and_set_thread_id(self):
        h = run({"op": "headers", "headers": {"anthropic-beta": "x", "authorization": "Bearer k"}, "sessionId": "sess-1"})["headers"]
        self.assertIsNone(h["anthropic-beta"])
        self.assertEqual(h["thread-id"], "sess-1")
        self.assertEqual(h["authorization"], "Bearer k")

    def test_session_id_outside_router_pattern_sets_no_thread_id(self):
        # The router's Messages ingress refuses a thread-id outside ^[a-zA-Z0-9._:-]{1,200}$ with a 400: such an id
        # is not sent (the conversation then has no placement), never turned into a refusal.
        for sid in ("has space", "a/b", "x" * 201, "\u00e9t\u00e9"):
            with self.subTest(sid=sid[:20]):
                h = run({"op": "headers", "headers": {}, "sessionId": sid})["headers"]
                self.assertNotIn("thread-id", h)
        h = run({"op": "headers", "headers": {}, "sessionId": "019b1f2e-7c3d-7a10-9f00-0123456789ab"})["headers"]
        self.assertEqual(h["thread-id"], "019b1f2e-7c3d-7a10-9f00-0123456789ab")

    def test_beta_header_is_removed_in_any_letter_case(self):
        # pi-ai and the SDK both match the header case-insensitively; a differently cased key must not survive next to
        # (or instead of) the null that removes it.
        given = {"Anthropic-Beta": "x", "anthropic-beta": "y", "ANTHROPIC-BETA": "z", "X-Router-Route": "pool-claude"}
        h = run({"op": "headers", "headers": given, "sessionId": "sess-1"})["headers"]
        self.assertEqual([k for k in h if k.lower() == "anthropic-beta"], ["anthropic-beta"])
        self.assertIsNone(h["anthropic-beta"])
        self.assertEqual(h["X-Router-Route"], "pool-claude")
        self.assertEqual(h["thread-id"], "sess-1")

    def test_no_session_id_sets_no_thread_id(self):
        h = run({"op": "headers", "headers": {"anthropic-beta": "x"}, "sessionId": None})["headers"]
        self.assertNotIn("thread-id", h)
        self.assertIsNone(h["anthropic-beta"])


@unittest.skipUnless(NODE, "node is not on PATH")
class Hooks(unittest.TestCase):
    """Every Claude request Pi makes goes through one stream: the agent's turns, its compaction and branch summaries
    (sent without the request hooks: refused 400 on 2026-12-12 until this), and pi-subagents' foreground children
    (in-process sessions that load no ambient extension: they had no thread-id). So the extension registers
    llm-router-claude with a stream that normalizes the payload after the caller's own onPayload and sets thread-id
    from the request's own session id, and registers no hooks."""

    def hooks(self, provider="llm-router-claude", caller=True, session="sess-2", headers=None, imports=None):
        case = {"op": "hooks", "provider": provider, "payload": full_payload(), "callerOnPayload": caller}
        if imports is not None:
            case["imports"] = imports
        if session is not None:
            case["streamSessionId"] = session
        if headers is not None:
            case["streamHeaders"] = headers
        return run(case)

    def test_registers_only_the_provider_stream(self):
        r = self.hooks()
        self.assertEqual(r["registered"], [])
        self.assertEqual(r["providers"], [{"name": "llm-router-claude", "api": "anthropic-messages", "keys": ["api", "streamSimple"]}])

    def test_turn_payload_normalized_after_caller_hook(self):
        out = self.hooks(caller=True)["streamed"]
        self.assertTrue(out["callerSaw"])
        for key in ("betas", "thinking", "metadata"):
            self.assertNotIn(key, out)
        self.assertNotIn("cache_control", out["system"][0])
        self.assertEqual(out["messages"][2]["content"][1]["cache_control"], HINT)

    def test_summary_payload_normalized_without_caller_hook(self):
        out = self.hooks(caller=False)["streamed"]
        self.assertNotIn("callerSaw", out)
        for key in ("betas", "thinking", "metadata"):
            self.assertNotIn(key, out)
        self.assertEqual(out["output_config"], {"effort": "medium"})

    def test_thread_id_from_the_request_session(self):
        r = self.hooks(session="019b1f2e-7c3d-7a10-9f00-0123456789ab", headers={"x-other": "1"})
        self.assertEqual(r["streamedHeaders"], {"x-other": "1", "anthropic-beta": None,
                                                "thread-id": "019b1f2e-7c3d-7a10-9f00-0123456789ab"})

    def test_no_or_invalid_session_sets_no_thread_id(self):
        for session in (None, "", "has space", "x" * 201):
            with self.subTest(session=str(session)[:12]):
                r = self.hooks(session=session, headers={"x-other": "1"})
                self.assertEqual(r["streamedHeaders"], {"x-other": "1", "anthropic-beta": None})

    def test_subpath_streamSimple_is_preferred_when_it_resolves(self):
        r = self.hooks()
        self.assertEqual((r["via"], r["baseSource"], r["loadError"]), ("subpath", "api/anthropic-messages", None))

    def test_falls_back_to_the_legacy_alias_when_the_subpath_does_not_resolve(self):
        for subpath in ("missing", "no-function"):
            with self.subTest(subpath=subpath):
                r = self.hooks(imports={"subpath": subpath})
                self.assertEqual((r["via"], r["baseSource"], r["loadError"]), ("root-api", "anthropicMessagesApi", None))
                self.assertEqual(r["streamed"]["output_config"], {"effort": "medium"})

    def test_falls_back_to_the_deprecated_alias_last(self):
        r = self.hooks(imports={"subpath": "missing", "root": "legacy-only"})
        self.assertEqual((r["via"], r["baseSource"], r["loadError"]), ("legacy", "legacy-alias", None))

    def test_a_throwing_anthropicMessagesApi_falls_back_to_the_alias(self):
        r = self.hooks(imports={"subpath": "missing", "root": "api-throws"})
        self.assertEqual((r["via"], r["baseSource"], r["loadError"]), ("legacy", "legacy-alias", None))

    def test_fails_loudly_when_neither_stream_exists(self):
        r = self.hooks(imports={"subpath": "missing", "root": "missing"})
        self.assertIn("unavailable", r["loadError"])
        self.assertEqual(r["providers"], [])

    def test_other_provider_untouched(self):
        for provider in ("llm-router-codex", "llm-router-local", "openai-codex", None):
            with self.subTest(provider=provider):
                r = self.hooks(provider=provider)
                self.assertIsNone(r["streamed"])


if __name__ == "__main__":
    unittest.main()
