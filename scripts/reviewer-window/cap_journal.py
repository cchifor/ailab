"""Supplement both independent limits with per-request evidence from the router journal."""
import json
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode

from window_api import HOSTS, request

PROVIDERS = {"reviewer-1": "claude", "reviewer-2": "codex"}
# (packaged, legacy) in the signed window plan. Lab pairs are disposable.
WINDOW_KEYS = {"reviewer-1": ("key_c19cc30b15eb", "key_f856495c9b0c"),
               "reviewer-2": ("key_aaf98a32f70f", "key_4fdbe2b833fe")}
URL = "http://127.0.0.1:8787/admin/v1/trajectories"
LIMIT = 500
SKEW = 2


class Trip(Exception):
    pass


def count(value):
    if type(value) is not int or value < 0:
        raise Trip("STALE-COUNTER invalid count")
    return value


def plan(path):
    bindings = json.loads(path.read_text())
    if HOSTS != {"reviewer-1": 18478, "reviewer-2": 28478} or set(bindings) != set(PROVIDERS):
        raise Trip("wrong reviewer hosts")
    seen = set()
    pairs = {}
    for host, provider in PROVIDERS.items():
        row = bindings[host]
        accounts = row["accounts"]
        pairs[host] = row["key"], row["legacy_key"]
        if (row["route"] != f"pool-{provider}"
                or not all(re.fullmatch(r"key_[a-zA-Z0-9_-]+", key) for key in pairs[host])
                or not isinstance(accounts, list) or not accounts
                or not all(isinstance(a, str) and a for a in accounts)
                or len(set(accounts)) != len(accounts) or seen.intersection(accounts)):
            raise Trip(f"wrong binding for {host}")
        seen.update(accounts)
    keys = {key for pair in pairs.values() for key in pair}
    if len(keys) != 4:
        raise Trip("duplicate reviewer key")
    if any(key in keys for pair in WINDOW_KEYS.values() for key in pair) and pairs != WINDOW_KEYS:
        raise Trip("wrong packaged or legacy window key")
    return bindings


@dataclass(frozen=True)
class Completion:
    account: str
    ended: int
    input: int
    output: int
    cached_input: int
    cache_write: int
    cache_write_1h: int
    reasoning: int

    @classmethod
    def read(cls, row):
        u = row["usage"]
        call = cls(row["accountId"], count(row["endedAt"]), count(u["inputTokens"]), count(u["outputTokens"]),
                   count(u.get("cachedInputTokens", 0)), count(u.get("cacheWriteTokens", 0)),
                   count(u.get("cacheWrite1hInputTokens", 0)), count(u.get("reasoningTokens", 0)))
        if (u["confidence"] != "exact" or u.get("scope") or not call.input + call.output
                or call.cached_input + call.cache_write > call.input or call.reasoning > call.output
                or call.cache_write_1h > call.cache_write
                or call.ended < row["startedAt"]):
            raise Trip("STALE-COUNTER unmetered or inconsistent completion")
        return call


class Journal:
    """Track a bounded window after an idle anchor. Refuse truncation and rewritten history."""
    def __init__(self, host, binding):
        self.provider = PROVIDERS[host]
        self.binding = binding
        self.principal = "key:" + binding["key"]
        rows = self.rows()
        if any(row["status"] == "open" for row in rows):
            raise Trip("open request at journal baseline")
        self.anchor = rows[0]["id"] if rows else None
        self.start = count(rows[0]["startedAt"]) if rows else None
        self.calls = {}
        self.open = set()

    def rows(self):
        params = urlencode({"principal": self.principal, "limit": LIMIT})
        rows, _ = request(f"{URL}?{params}", "ROUTER_ADMIN_TOKEN")
        if (not isinstance(rows, list) or len({r["id"] for r in rows}) != len(rows)
                or any(r["principalId"] != self.principal or not r["id"] for r in rows)
                or any(count(a["startedAt"]) < count(b["startedAt"]) for a, b in zip(rows, rows[1:]))):
            raise Trip("invalid journal page")
        # Check even the anchor and open calls. A future completion could
        # otherwise evade both the reply and exporter due counts.
        latest = (time.time() + SKEW) * 1000
        for row in rows:
            if (count(row["startedAt"]) > latest
                    or (row.get("endedAt") is not None and count(row["endedAt"]) > latest)):
                raise Trip("STALE-COUNTER future journal timestamp")
        return rows

    def poll(self):
        rows = self.rows()
        if self.anchor is not None:
            for i, row in enumerate(rows):
                if row["id"] == self.anchor:
                    rows = rows[:i]
                    break
            else:
                raise Trip("lost journal anchor")
        elif len(rows) >= LIMIT:
            raise Trip("journal page full")
        calls, opened = {}, set()
        for row in rows:
            rid = row["id"]
            if (row.get("route", row["model"]) != self.binding["route"] or row["incomplete"] is not False
                    or count(row["attempts"]) > 1):
                raise Trip("unexpected route, incomplete or retried request")
            if row["status"] == "open":
                opened.add(rid)
                continue
            target = row["resolvedTarget"]
            if (row["status"] != "complete" or row["attempts"] != 1
                    or target["provider"] != self.provider or target["accountId"] != row["accountId"]
                    or row["accountId"] not in self.binding["accounts"]):
                raise Trip("unexpected serving account or failed request")
            calls[rid] = Completion.read(row)
        if (not self.calls.items() <= calls.items() or self.open - opened - calls.keys()):
            raise Trip("journal regression")
        self.calls, self.open = calls, opened


def proof(journals, path):
    # The probe operator records the response IDs independently. No arbitrary
    # request (even on the right key) can stand in for the designated probe.
    if not path.exists():
        return False
    expected = json.loads(path.read_text())
    actual = {}
    accounts = {a for j in journals.values() for a in j.binding["accounts"]}
    for journal in journals.values():
        for rid, call in journal.calls.items():
            if call.account in actual or rid in actual.values():
                raise Trip("non-isolated probes")
            actual[call.account] = rid
    if actual != expected or set(actual) != accounts or any(j.open for j in journals.values()):
        raise Trip("probe IDs or coverage mismatch")
    return True
