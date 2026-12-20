"""Attended stop rules for the two reviewer keys. Never executes the stop."""
import argparse
import json
import queue
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from window_api import HOSTS, request, reviewer

STOP = "(cd ansible && ansible-playbook reviewers.yml -t reviewbot -e pr_reviewer_mode=off)"
ROUTER = "http://127.0.0.1:8787/admin/v1/keys"
DAYS = 30
POLL_SECONDS = 3
MAX_GAP_SECONDS = 3 * POLL_SECONDS
STARTUP_SECONDS = 180


class Trip(Exception):
    pass


def clock():
    # Linux CLOCK_MONOTONIC excludes time spent suspended.
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.time()


def count(value):
    if type(value) is not int or value < 0:
        raise Trip("STALE-COUNTER invalid count")
    return value


@dataclass(frozen=True)
class Sample:
    requests: int
    tokens: int
    completed: int
    opened: int
    unknown: int
    first: int | None
    since: int


def usage(key):
    body, _ = request(f"{ROUTER}/{key}/usage?days={DAYS}", "ROUTER_ADMIN_TOKEN")
    u = body["usage"]
    routes = u["routes"]
    calls = count(u["requests"])
    tokens = count(u["inputTokens"]) + count(u["outputTokens"])
    since = count(u["since"])
    first = u["firstAt"]
    completed, opened = count(u["completed"]), count(u["open"])
    if (body["key"]["id"] != key or body["days"] != DAYS or not isinstance(routes, list)
            or sum(count(r["requests"]) for r in routes) != calls
            or sum(count(r["tokens"]) for r in routes) != tokens
            or completed + opened > calls or count(u["unattributed"]) or count(u["unattributable"])
            or (calls and count(first) < since) or (not calls and first is not None)
            or abs(since + DAYS * 86400000 - time.time() * 1000) > 30000):
        raise Trip(f"STALE-COUNTER {key} incomplete, inconsistent or old usage")
    return Sample(calls, tokens, completed, opened, count(u["usageUnknown"]), first, since)


def replies(host, finishing):
    status = reviewer(host)
    if finishing and (status["paused"] is not True or status["jobs"] != []):
        raise Trip(f"{host} still active at handoff")
    seats = status["seats"]
    if len(seats) != 1 or seats[0]["name"] != "router":
        raise Trip(f"STALE-COUNTER {host} unexpected seats")
    return count(seats[0]["reviews"])


def bounded_sample(key, deadline, host=None, finishing=False):
    # Status and usage share the remaining time. A trickling response can
    # keep a socket alive indefinitely, so never wait for the worker on exit.
    result = queue.Queue()

    def read():
        try:
            reviews = replies(host, finishing) if host else None
            result.put((usage(key), reviews))
        except Exception as exc:
            result.put(exc)

    if clock() >= deadline:
        raise Trip(f"MONITORING GAP {key}")
    threading.Thread(target=read, daemon=True).start()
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
    def __init__(self, key, initial, request_limit, token_limit):
        if initial.opened:
            raise Trip(f"{key} requests already in flight at baseline")
        self.key = key
        self.limits = {"requests": initial.requests + request_limit, "tokens": initial.tokens + token_limit}
        self.previous = initial
        self.last_sample = clock()
        self.reviews = 0
        self.ahead = 0
        print(key, "baseline", json.dumps(asdict(initial)), "trip at", self.limits, flush=True)

    def check_gap(self):
        now = clock()
        elapsed = now - self.last_sample
        if not 0 <= elapsed <= MAX_GAP_SECONDS:
            raise Trip(f"MONITORING GAP {self.key} {elapsed:.2f}s since last sample")
        return now

    def poll(self, host=None, finishing=False):
        self.check_gap()
        deadline = self.last_sample + MAX_GAP_SECONDS
        return self.check(*bounded_sample(self.key, deadline, host, finishing))

    def check(self, current, reviews):
        sampled = self.check_gap()
        old = self.previous
        print(self.key, json.dumps(asdict(current)), "reviews", reviews, flush=True)
        # Usage is rolling. Losing the oldest request can mask new work even
        # when both totals grew. An aged-out baseline invalidates the run.
        if (current.since <= old.since or (old.first is not None and current.first != old.first)
                or current.requests < old.requests or current.tokens < old.tokens
                or current.completed < old.completed or current.unknown != old.unknown
                or (reviews is not None and reviews < self.reviews)):
            raise Trip(f"STALE-COUNTER {self.key} reset, expiry or missing token accounting")
        # A request opens before the model replies. Compare completions,
        # allowing one poll for a completion sampled just before status advances.
        completed = current.completed - old.completed
        new = reviews - self.reviews if reviews is not None else 0
        if (completed > current.requests - old.requests + old.opened
                or new > self.ahead + completed or (completed and current.tokens == old.tokens)):
            raise Trip(f"STALE-COUNTER {self.key} replies without corresponding usage")
        if reviews is None:
            self.ahead += completed  # first status covers all work since startup
        else:
            self.ahead = max(0, completed - max(0, new - self.ahead))
            self.reviews = reviews
        self.previous = current
        self.last_sample = sampled
        return {field for field, threshold in self.limits.items() if getattr(current, field) >= threshold}


def selftest(key):
    initial, _ = bounded_sample(key, clock() + MAX_GAP_SECONDS)
    guard = Guard(key, initial, 1, 1)
    print("Generate one metered request on", key, flush=True)
    deadline = clock() + STARTUP_SECONDS
    proven = set()
    while clock() < deadline:
        time.sleep(POLL_SECONDS)
        hits = guard.poll()
        if clock() >= deadline:
            break
        for field in sorted(hits - proven):
            print("SELFTEST TRIP", key, field, STOP, flush=True)
        proven.update(hits)
        if proven == {"requests", "tokens"}:
            print("PASS both live caps", key, flush=True)
            return
    raise Trip(f"STALE-COUNTER {key} live proofs incomplete")


def watch(keys, requests, tokens, ready):
    # Start with publishers stopped. Bound the operator handoff to live status.
    finish = Path(str(ready) + ".finish")
    if ready.exists() or finish.exists():
        raise Trip("stale activation file")
    guards = {}
    baseline_deadline = clock() + MAX_GAP_SECONDS
    for host, key in zip(HOSTS, keys):
        initial, _ = bounded_sample(key, baseline_deadline)
        guards[host] = Guard(key, initial, requests, tokens)
    deadline = clock() + STARTUP_SECONDS
    print(f"ARMED router limits, waiting up to {STARTUP_SECONDS}s for activation file", flush=True)
    active = False
    while True:
        time.sleep(POLL_SECONDS)
        if not active:
            seen = ready.exists()
            if clock() >= deadline:
                raise Trip("STALE-COUNTER reviewer startup timeout")
            if seen:
                active = True
                print("Checking both reviewer status feeds", flush=True)
        finishing = active and finish.exists()
        for host, guard in guards.items():
            hits = guard.poll(host if active else None, finishing)
            if hits:
                raise Trip(f"{host} {guard.key} limit reached: {', '.join(sorted(hits))}")
            if finishing and guard.previous.opened:
                raise Trip(f"{host} requests still open at handoff")
        if finishing:
            print("DRAINED both hosts, end of phase", flush=True)
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--selftest-live", metavar="KEY")
    mode.add_argument("--keys", nargs=2, metavar=("REVIEWER_1_KEY", "REVIEWER_2_KEY"))
    parser.add_argument("--requests", type=int, help="additional requests per key")
    parser.add_argument("--tokens", type=int, help="additional input plus output tokens per key")
    parser.add_argument("--ready-file", type=Path, help="touch once both fresh services are up")
    args = parser.parse_args()
    keys = args.keys or [args.selftest_live]
    if len(set(keys)) != len(keys) or not all(re.fullmatch(r"key_[a-zA-Z0-9_-]+", k) for k in keys):
        parser.error("supply distinct router key IDs")
    if args.keys and (not args.ready_file or (args.requests or 0) <= 0 or (args.tokens or 0) <= 0):
        parser.error("--keys requires --ready-file and positive --requests and --tokens")
    try:
        if args.keys:
            watch(keys, args.requests, args.tokens, args.ready_file)
        else:
            selftest(args.selftest_live)
    except (Exception, KeyboardInterrupt) as exc:
        # Never echo HTTP response bodies or credentials in exception text.
        reason = str(exc) if isinstance(exc, Trip) else f"STALE-COUNTER unreadable ({type(exc).__name__})"
        print(f"TRIP {reason}\nSTOP BOTH HOSTS NOW\n{STOP}", flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
