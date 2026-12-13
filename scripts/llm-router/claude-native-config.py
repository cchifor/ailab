#!/usr/bin/env python3
"""claude-native-config.py: llm-router's live settings for Claude over native Messages, as recorded operations.

ADR 0047; plan docs/superpowers/plans/2026-12-12-claude-native-messages.md (rulings R2, R6, R12, R13).

The router keeps these settings in its composition file (plugins.yml), edited through
PATCH /admin/v1/plugins/<id>/config. That call REPLACES the plugin's values and needs the current revision in
If-Match, so each operation reads the effective values, changes only its own keys, keeps every other key, and
sends one PATCH. A concurrent edit makes it fail (409), never retry over someone else's change. Nothing is sent in
a dry run (the default) or when the values already match. Pool changes are verified on the synced route in
/admin/v1/config. Settings set by the deployment (ROUTER_PLUGIN_CONFIG) are refused: the router would refuse them,
and a redeploy would revert them.

The router returns schema-normalized values (a key's default when it is not stored). The keys this change introduces
(provider-claude clientHints, default refuse; a pool's anthropicMessages, default absent) are stored only when they
differ from that default, so the stored settings stay loadable by an older router; values are compared the same way.
The view cannot tell a stored default from an absent key, so a removal (client-hints remove|refuse, undeclare) is
always sent, even when the view already shows the default.
In --execute mode a pool operation always verifies the synced route, also when the settings already match.

Operations (each forward one has its reverse; an older router refuses keys it does not know, so a rollback
REMOVES them):
  placement           pool-claude: placement conversation, timeoutMs 300000, idleTimeoutMs 600000 (as pool-codex)
  unplace             pool-claude: remove placement, timeoutMs and idleTimeoutMs (their state before R6)
  declare             pool-claude: anthropicMessages true (needs the router with T14)
  undeclare           pool-claude: remove anthropicMessages
  client-hints drop|refuse   provider-claude: clientHints (needs the router with T11)
  client-hints remove        provider-claude: remove clientHints

Usage: python scripts/llm-router/claude-native-config.py <operation> [value] [--execute]
The admin token is read from the cluster (kubectl --context admin@ai, secret llm-router/llm-router-auth) and is
never printed. Read-only until --execute.
"""
import argparse
import base64
import http.client
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

POOL = "pool-claude"
PLACEMENT = {"placement": "conversation", "timeoutMs": 300000, "idleTimeoutMs": 600000}
HINTS = ("drop", "refuse")
# Keys introduced by this change, with the value that means "not set": stored only when different.
PROVIDER_DEFAULTS = {"clientHints": "refuse"}
POOL_DEFAULTS = {"anthropicMessages": False}
USER_AGENT = "ailab-operator/1.0"


class Failure(Exception):
    pass


class Router:
    def __init__(self, base_url, token):
        self.base = base_url.rstrip("/")
        self.token = token

    def call(self, method, path, body=None, if_match=None):
        headers = {"Authorization": "Bearer " + self.token, "User-Agent": USER_AGENT, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if if_match is not None:
            headers["If-Match"] = f'"{if_match}"'
        unknown = "; whether the router applied it is unknown, read the settings back" if method != "GET" else ""
        try:
            req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read() or b"{}"
        except urllib.error.HTTPError as e:
            try:
                code = json.loads(e.read()).get("error", {}).get("code", "")
            except (ValueError, OSError, http.client.HTTPException):
                code = ""
            raise Failure(f"{method} {path}: HTTP {e.code} {code}".rstrip()) from None
        except (OSError, http.client.HTTPException) as e:  # URLError, timeout, reset, truncated reply
            raise Failure(f"{method} {path}: network error ({type(e).__name__}){unknown}") from None
        except ValueError:  # urlopen refuses the URL itself (no scheme)
            raise Failure(f"{self.base!r} is not a usable URL; check --base-url") from None
        try:
            return json.loads(raw)
        except ValueError:
            raise Failure(f"{method} {path}: unreadable reply (not JSON){unknown}") from None

    def settings(self, plugin):
        view = self.call("GET", f"/admin/v1/plugins/{plugin}/config")
        if view.get("source") == "deployment":
            raise Failure(f"{plugin}: its settings come from the deployment (ROUTER_PLUGIN_CONFIG); "
                          "change them there, not here")
        return view

    def route(self, alias):
        policies = self.call("GET", "/admin/v1/config").get("policies", [])
        return next((p for p in policies if p.get("alias") == alias), None)


def change_pool(values, op):
    """New smart-pools values with pool-claude changed by `op`; the input is not modified."""
    new = json.loads(json.dumps(values))
    pool = next((p for p in new.get("pools", []) if p.get("name") == POOL), None)
    if pool is None:
        raise Failure(f"smart-pools has no pool named {POOL}; nothing was sent")
    if op == "placement":
        pool.update(PLACEMENT)
    elif op == "unplace":
        for k in PLACEMENT:
            pool.pop(k, None)
    elif op == "declare":
        pool["anthropicMessages"] = True
    elif op == "undeclare":
        pool.pop("anthropicMessages", None)
    return new


def normalize_provider(values):
    return {k: v for k, v in values.items() if not (k in PROVIDER_DEFAULTS and v == PROVIDER_DEFAULTS[k])}


def normalize_pools(values):
    new = json.loads(json.dumps(values))
    for pool in new.get("pools", []):
        for k, default in POOL_DEFAULTS.items():
            if pool.get(k) == default:
                pool.pop(k)
    return new


def expected_route(op):
    """(keys that must equal a value, keys that must be absent) on the synced route."""
    if op == "placement":
        return PLACEMENT, ()
    if op == "unplace":
        return {}, tuple(PLACEMENT)
    if op == "declare":
        return {"anthropicMessages": True}, ()
    return {}, ("anthropicMessages",)


def diff(before, after):
    keys = sorted(set(before) | set(after))
    return {k: [before.get(k, "<absent>"), after.get(k, "<absent>")] for k in keys if before.get(k) != after.get(k)}


def wait_for_route(router, op, sync_timeout):
    must, absent = expected_route(op)
    deadline = time.monotonic() + sync_timeout
    while True:
        r = router.route(POOL)
        if r is not None and all(r.get(k) == v for k, v in must.items()) and not any(k in r for k in absent):
            return
        if time.monotonic() > deadline:
            what = "is not in /admin/v1/config" if r is None else f"did not sync within {sync_timeout}s"
            raise Failure(f"route {POOL} {what}; the pool settings are saved")
        time.sleep(1)


def run(router, op, value, execute, sync_timeout):
    if op == "client-hints":
        plugin = "provider-claude"
        view = router.settings(plugin)
        before = normalize_provider(view.get("values", {}))
        after = dict(before)
        if value == "remove":
            after.pop("clientHints", None)
        else:
            after["clientHints"] = value
        after = normalize_provider(after)
        changes = diff(before, after)
        normalize = normalize_provider
    else:
        plugin = "smart-pools"
        view = router.settings(plugin)
        before = normalize_pools(view.get("values", {}))
        after = normalize_pools(change_pool(before, op))
        old = next(p for p in before.get("pools", []) if p.get("name") == POOL)
        new = next(p for p in after.get("pools", []) if p.get("name") == POOL)
        changes = {f"{POOL}.{k}": v for k, v in diff(old, new).items()}
        normalize = normalize_pools

    label = f"{op}{' ' + value if value else ''}"
    removal = op == "undeclare" or (op == "client-hints" and value in ("remove", "refuse"))
    for k, (a, b) in changes.items():
        print(f"  {plugin}: {k}: {json.dumps(a)} -> {json.dumps(b)}")
    send = bool(changes) or removal
    if removal and not changes:
        print(f"  {plugin}: the view shows the default; the removal is sent anyway (a stored default looks the same)")
    if not execute:
        print(f"DRY RUN: {label} would send one PATCH to {plugin}; rerun with --execute" if send
              else f"{label}: no change ({plugin} already matches); nothing would be sent")
        return 0
    if send:
        router.call("PATCH", f"/admin/v1/plugins/{plugin}/config", {"values": after}, if_match=view["revision"])
        print(f"{label}: {plugin} settings saved; verifying")
    try:
        if send and normalize(router.settings(plugin).get("values", {})) != after:
            raise Failure(f"{plugin}: the saved values differ from the values sent")
        if plugin == "smart-pools":
            wait_for_route(router, op, sync_timeout)
    except Failure as e:
        if send:
            raise Failure(f"the settings were saved (above), but verification failed: {e}") from None
        raise
    print(f"{label}: {'applied and verified' if send else 'no change needed; verified'}")
    return 0


def admin_token():
    try:
        raw = subprocess.run(["kubectl", "--context", "admin@ai", "-n", "llm-router", "get", "secret",
                              "llm-router-auth", "-o", "jsonpath={.data.admin-token}"],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:  # kubectl missing or refused: nothing was sent
        detail = (e.stderr or "").strip().splitlines()[-1:] if isinstance(e, subprocess.CalledProcessError) else []
        raise Failure("could not read the admin token with kubectl (--context admin@ai); nothing was sent"
                      + (f": {detail[0]}" if detail else "")) from None
    if not raw.strip():
        raise Failure("kubectl returned an empty admin token (secret llm-router/llm-router-auth, key admin-token); "
                      "nothing was sent")
    return base64.b64decode(raw).decode().strip()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("operation", choices=["placement", "unplace", "declare", "undeclare", "client-hints"])
    ap.add_argument("value", nargs="?", help="client-hints: drop | refuse | remove")
    ap.add_argument("--execute", action="store_true", help="send the change (default: dry run)")
    ap.add_argument("--base-url", default="https://router.chifor.me")
    ap.add_argument("--token", help=argparse.SUPPRESS)  # tests only; the real token comes from the cluster
    ap.add_argument("--sync-timeout", type=float, default=60.0)
    a = ap.parse_args(argv)
    if a.operation == "client-hints" and a.value not in (*HINTS, "remove"):
        ap.error("client-hints needs drop, refuse or remove")
    if a.operation != "client-hints" and a.value is not None:
        ap.error(f"{a.operation} takes no value")
    try:
        router = Router(a.base_url, a.token or admin_token())
        return run(router, a.operation, a.value, a.execute, a.sync_timeout)
    except Failure as e:
        print(f"FAILED: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
