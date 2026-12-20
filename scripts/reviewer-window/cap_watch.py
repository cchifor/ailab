"""Attended freeze-wide stop rules for the two reviewer keys. Never executes the stop."""
import argparse
import http.client
import json
import queue
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from cap_alarm import trip
from cap_controls import MARKERS, advance, markers
from cap_journal import Journal, PROVIDERS, Trip, count, plan, proof
from window_api import request, reviewer

STOP = "(cd ansible && ansible-playbook -i ../inventory/hosts.yml reviewers.yml -t reviewbot -e pr_reviewer_mode=off)"
ROUTER = "http://127.0.0.1:8787/admin/v1/keys"
DAYS = 30
POLL_SECONDS = 3
MAX_GAP_SECONDS = 3 * POLL_SECONDS
STARTUP_SECONDS = 180
USAGE_MS = DAYS * 86400000


def clock():
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.time()


@dataclass(frozen=True)
class Sample:
    requests: int
    input: int
    output: int
    completed: int
    opened: int
    unknown: int
    first: int | None
    last: int | None
    since: int
    journal_since: int

    @property
    def tokens(self):
        # The router already includes cache reads/writes and reasoning.
        return self.input + self.output


def usage(key):
    body, _ = request(f"{ROUTER}/{key}/usage?days={DAYS}", "ROUTER_ADMIN_TOKEN")
    u = body["usage"]
    routes = u["routes"]
    calls = count(u["requests"])
    inp, out = count(u["inputTokens"]), count(u["outputTokens"])
    since = count(u["since"])
    first, last = u["firstAt"], u["lastAt"]
    completed, opened = count(u["completed"]), count(u["open"])
    if (body["key"]["id"] != key or body["days"] != DAYS or not isinstance(routes, list)
            or sum(count(r["requests"]) for r in routes) != calls
            or sum(count(r["tokens"]) for r in routes) != inp + out
            or completed + opened > calls or count(u["unattributed"]) or count(u["unattributable"])
            or (calls and not since <= count(first) <= count(last) <= since + USAGE_MS)
            or (not calls and (first is not None or last is not None))
            or abs(since + USAGE_MS - time.time() * 1000) > 30000):
        raise Trip(f"STALE-COUNTER {key} incomplete, inconsistent or old usage")
    return Sample(calls, inp, out, completed, opened, count(u["usageUnknown"]), first, last, since,
                  count(u["journalSince"]))


def legacy(host):
    # Independent SSH forwards to node_exporter. Legacy writes the textfile every 15s.
    port = {"reviewer-1": 19100, "reviewer-2": 29100}[host]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/metrics")
        response = conn.getresponse()
        if response.status != 200:
            raise Trip("legacy metrics unavailable")
        body = response.read().decode()
    finally:
        conn.close()
    persona = PROVIDERS[host]
    heartbeat, = re.findall(r'^reviewbot_heartbeat_timestamp_seconds\{persona="' + persona
                            + r'"\} ([0-9.e+]+)$', body, re.M)
    reviews, = re.findall(r'^reviewbot_llm_seat_reviews_total\{persona="' + persona
                          + r'",seat="r"\} ([0-9]+)$', body, re.M)
    if not -2 <= time.time() - float(heartbeat) <= 25:
        raise Trip("stale legacy metrics")
    return int(reviews)


def replies(host, finishing):
    status = reviewer(host)
    if finishing and (status["paused"] is not True or status["jobs"] != []):
        raise Trip(f"{host} still active at handoff")
    seats = status["seats"]
    if len(seats) != 1 or seats[0]["name"] != "router":
        raise Trip(f"STALE-COUNTER {host} unexpected seats")
    return count(seats[0]["reviews"])


def bounded(key, deadline, read):
    # Never join a worker stuck on a trickling response. All reads and both
    # hosts share the remaining deadline, including at the first baseline.
    result = queue.Queue()

    def worker():
        try:
            result.put(read())
        except Exception as exc:
            result.put(exc)

    if clock() >= deadline:
        raise Trip(f"MONITORING GAP {key}")
    threading.Thread(target=worker, daemon=True).start()
    try:
        sample = result.get(timeout=max(0, deadline - clock()))
    except queue.Empty:
        raise Trip(f"MONITORING GAP {key}") from None
    if clock() > deadline:
        raise Trip(f"MONITORING GAP {key}")
    if isinstance(sample, Exception):
        raise sample
    return sample


class Guard:
    def __init__(self, host, binding, requests, tokens, testing):
        self.host = host
        self.key = binding["key"]
        self.journal = Journal(host, binding)
        self.initial = self.previous = usage(self.key)
        if self.initial.opened or (self.initial.requests and self.journal.start != self.initial.last):
            raise Trip(f"{self.key} busy or mismatched journal baseline")
        # Use the router's fixed baseline instant, not the advancing query start.
        self.baseline_ms = self.initial.since + USAGE_MS
        self.check_coverage(self.initial)
        self.limits = {"requests": self.initial.requests + requests, "tokens": self.initial.tokens + tokens}
        self.base_reviews = self.reviews = 0 if testing else legacy(host)
        self.base_calls = 0
        print(host, self.key, "baseline", self.baseline_ms, asdict(self.initial), "trip at", self.limits, flush=True)

    def check_coverage(self, sample):
        if sample.journal_since > self.baseline_ms:
            raise Trip(f"STALE-COUNTER {self.key} journalSince past baseline")

    def read_usage(self, old):
        current = usage(self.key)
        self.check_coverage(current)
        # Re-reads can share a millisecond, but must advance from the last poll.
        if (current.since <= self.previous.since or current.since < old.since
                or (old.first is not None and current.first != old.first)
                or current.requests < old.requests or current.input < old.input or current.output < old.output
                or current.completed < old.completed or current.unknown != old.unknown):
            raise Trip(f"STALE-COUNTER {self.key} reset or expiry")
        return current

    def matches(self, current):
        calls = self.journal.calls
        base = self.initial
        return (current.requests - base.requests == len(calls) + len(self.journal.open)
                and current.opened == len(self.journal.open) and current.completed - base.completed == len(calls)
                and current.input - base.input == sum(c.input for c in calls.values())
                and current.output - base.output == sum(c.output for c in calls.values()))

    def poll(self, phase):
        draining = phase in ("legacy.drained", "hold.drained", "finish")
        observed = None
        if phase in ("legacy", "legacy.drained"):
            observed = legacy(self.host)
        elif phase in ("hold.ready", "hold.drained", "cut.ready", "finish.authorized", "finish"):
            observed = replies(self.host, draining)
        self.journal.poll()
        current = self.read_usage(self.previous)
        if not self.matches(current):
            # A request may have opened or completed between the two reads.
            # Bracket one retry inside the same bounded poll for both hosts.
            self.journal.poll()
            current = self.read_usage(current)
            self.journal.poll()
            if not self.matches(current):
                raise Trip(f"STALE-COUNTER {self.key} journal mismatch")
        calls = self.journal.calls
        print(self.key, json.dumps(asdict(current)), "reviews", observed, "journal delta",
              {k: sum(getattr(c, k) for c in calls.values())
               for k in ("input", "output", "cached_input", "cache_write", "cache_write_1h", "reasoning")}, flush=True)
        if phase == "stopped" and current.requests != self.previous.requests:
            raise Trip("activity between phases")
        if observed is not None:
            # Status was read first. A completion can lead its reply by one
            # poll (legacy has the additional textfile publication delay).
            served = observed - self.base_reviews
            delta = len(calls) - self.base_calls
            lag = 25 if phase == "legacy" else 0
            due = sum(c.ended <= (time.time() - lag - MAX_GAP_SECONDS) * 1000 for c in calls.values())
            if (observed < self.reviews or served > delta or served < due - self.base_calls
                    or (draining and (served != delta or current.opened))):
                raise Trip(f"STALE-COUNTER {self.key} replies or drain disagree with usage")
            self.reviews = observed
        if draining:
            self.base_calls = len(calls)
            self.base_reviews = self.reviews = 0
        self.previous = current
        return {field for field, threshold in self.limits.items() if getattr(current, field) >= threshold}


def watch(bindings, keys, requests, tokens, end, directory=None, proof_file=None):
    if keys != [bindings[h]["key"] for h in PROVIDERS]:
        raise Trip("wrong reviewer host/key binding")
    testing = proof_file is not None
    if (proof_file.exists() if testing else markers(directory)):
        raise Trip("stale activation or proof files")
    if time.time() >= end:
        raise Trip("window already expired")
    start = clock()
    deadline = start + MAX_GAP_SECONDS
    guards = {h: bounded(b["key"], deadline, lambda: Guard(h, b, requests, tokens, testing))
              for h, b in bindings.items()}
    phase = "proof" if testing else "legacy"
    index, startup = 0, None
    print("ARMED key caps", phase, flush=True)
    print("HEARTBEAT keys", time.time(), phase, flush=True)
    last = clock()
    while True:
        time.sleep(POLL_SECONDS)
        deadline = last + MAX_GAP_SECONDS
        last = clock()
        if not testing:
            new = advance(index, markers(directory))
            if startup is not None and clock() >= startup:
                raise Trip("reviewer startup timeout")
            if new != index:
                index, phase = new, MARKERS[new - 1]
                startup = clock() + STARTUP_SECONDS if phase.endswith(".start") else None
        for guard in guards.values():
            hits = bounded(guard.key, deadline, lambda: guard.poll(phase))
            if hits and not testing:
                raise Trip(f"{guard.host} {guard.key} limit reached: {', '.join(sorted(hits))}")
            if testing:
                for field in sorted(hits):
                    print("SELFTEST TRIP", guard.key, field, STOP, flush=True)
        if clock() > deadline or time.time() >= end or (testing and clock() - start >= STARTUP_SECONDS):
            raise Trip("MONITORING GAP or window expired")
        print("HEARTBEAT keys", time.time(), phase, flush=True)
        if testing and proof({h: g.journal for h, g in guards.items()}, proof_file):
            print("PASS both live caps on each key", flush=True)
            return
        if phase in ("legacy.drained", "hold.drained"):
            print("DRAINED", phase, "caps still armed", flush=True)
            phase = "stopped"
        if phase == "finish":
            print("DRAINED both hosts, end of window", flush=True)
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--keys", nargs=2, required=True, metavar=("REVIEWER_1_KEY", "REVIEWER_2_KEY"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--selftest-live", type=Path, metavar="PROBE_IDS")
    mode.add_argument("--controls", type=Path)
    parser.add_argument("--window-end", type=int, help="UTC Unix seconds, including rollback")
    parser.add_argument("--requests", type=int)
    parser.add_argument("--tokens", type=int)
    args = parser.parse_args()
    if args.controls and not all(v and v > 0 for v in (args.requests, args.tokens, args.window_end)):
        parser.error("set positive --requests, --tokens and --window-end")
    try:
        bindings = plan(args.plan)
        if args.selftest_live:
            watch(bindings, args.keys, 1, 1, time.time() + STARTUP_SECONDS, proof_file=args.selftest_live)
        else:
            watch(bindings, args.keys, args.requests, args.tokens, args.window_end, args.controls)
    except (Exception, KeyboardInterrupt) as exc:
        reason = str(exc) if isinstance(exc, Trip) else f"STALE-COUNTER unreadable ({type(exc).__name__})"
        return trip(f"{reason}\nSTOP BOTH HOSTS NOW\n{STOP}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
