"""Attended freeze-wide cap using raw router scrapes on the operator's Prometheus forward."""
import argparse
import http.client
import json
import math
import queue
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

STOP = "(cd ansible && ansible-playbook reviewers.yml -t reviewbot -e pr_reviewer_mode=off)"
ROUTES = {"pool-codex", "pool-claude"}
PROVIDERS = {"codex", "claude"}
FIELDS = ("attempts", "tokens", "requests")
METRICS = {f"llm_router_{field}_total": field for field in FIELDS}
POLL = 5
MAX_GAP = 12
MAX_AGE = 45  # PodMonitor interval is 30s.
PROOF_SECONDS = 180


class Trip(Exception):
    pass


def clock():
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.time()


def query(omit_tokens=False):
    # A range selector in an instant query returns the original scrape timestamps.
    # Include up in the same response to catch a series stuck on a prior scrape.
    selector = '{job="llm-router",__name__=~"up|llm_router_(attempts|tokens|requests)_total"'
    if omit_tokens:
        selector += ',__name__!="llm_router_tokens_total"'
    params = urlencode({"query": selector + f"}}[{MAX_AGE}s]", "timeout": "4s"})
    conn = http.client.HTTPConnection("127.0.0.1", 9090, timeout=5)
    try:
        conn.request("GET", "/api/v1/query?" + params, headers={"User-Agent": "reviewer-prom/1.0 (dev-worker-3)"})
        response = conn.getresponse()
        if response.status != 200:
            raise Trip("Prometheus HTTP error")
        return json.load(response)
    finally:
        conn.close()


def bounded_query(deadline, omit_tokens=False):
    # A socket timeout alone allows a response trickling in forever.
    result = queue.Queue()

    def read():
        try:
            result.put(query(omit_tokens))
        except Exception as exc:
            result.put(exc)

    if clock() >= deadline:
        raise Trip("MONITORING GAP")
    threading.Thread(target=read, daemon=True).start()
    try:
        body = result.get(timeout=max(0, deadline - clock()))
    except queue.Empty:
        raise Trip("MONITORING GAP") from None
    if isinstance(body, Exception):
        raise body
    return body


def parse(body):
    if (body.get("status") != "success" or body.get("warnings")
            or body["data"]["resultType"] != "matrix"):
        raise Trip("incomplete Prometheus response")
    counters = {}
    seen = {field: set() for field in FIELDS}
    scrape = None
    now = time.time()
    for series in body["data"]["result"]:
        labels = series["metric"]
        name = labels["__name__"]
        if (labels["job"] != "llm-router" or not labels["instance"]
                or not all(isinstance(v, str) for v in labels.values())):
            raise Trip("invalid target")
        stamp, raw = series["values"][-1]
        if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                or not 0 <= now - stamp <= MAX_AGE):
            raise Trip("stale or invalid scrape timestamp")
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]+", raw) or int(raw) >= 2**53:
            raise Trip("invalid counter")
        value = int(raw)
        if name == "up":
            if scrape is not None or value != 1:
                raise Trip("ambiguous or failed router scrape")
            scrape = (labels["instance"], stamp)
            continue
        field = METRICS.get(name)
        if not field:
            raise Trip("invalid series")
        if field == "requests":
            if labels["route"] not in ROUTES:
                continue
            seen[field].add(labels["route"])
        else:
            # No route label here. Count all accounts, including failures and retries.
            if not labels["provider"] or not labels["account"] or (field == "tokens" and not labels["kind"]):
                raise Trip("invalid accounting labels")
            seen[field].add(labels["provider"])
        key = (field, tuple(sorted(labels.items())))
        if key in counters:
            raise Trip("duplicate series")
        counters[key] = (labels["instance"], stamp, value)

    if scrape is None:
        raise Trip("missing router scrape")
    if any((instance, ts) != scrape for instance, ts, _ in counters.values()):
        raise Trip("stale series or wrong target")
    for field in FIELDS:
        if not (ROUTES if field == "requests" else PROVIDERS) <= seen[field]:
            raise Trip(f"missing {field} series")
    return scrape[1], {key: value for key, (_, _, value) in counters.items()}


def totals(counters):
    result = dict.fromkeys((*FIELDS, *sorted(ROUTES)), 0)
    for (field, labels), value in counters.items():
        result[field] += value
        if field == "requests":
            result[dict(labels)["route"]] += value
    return result


class Guard:
    def __init__(self, limits):
        self.limits = limits
        self.last = clock()
        self.stamp, self.previous = self.sample()
        self.baseline = totals(self.previous)
        self.advanced = self.last
        print("baseline", self.stamp, self.baseline, "delta limits", limits, flush=True)

    def sample(self, omit_tokens=False):
        body = bounded_query(self.last + MAX_GAP, omit_tokens)
        sample = parse(body)
        now = clock()
        if not 0 <= now - self.last <= MAX_GAP:
            raise Trip("MONITORING GAP")
        self.last = now
        return sample

    def check(self):
        stamp, current = self.sample()
        if self.previous.keys() - current.keys():
            raise Trip("missing series")
        if any(current[k] < v for k, v in self.previous.items()):
            raise Trip("counter reset")
        if stamp < self.stamp or stamp - self.stamp > MAX_AGE or self.last - self.advanced > MAX_AGE:
            raise Trip("stale or skipped scrape")
        if stamp == self.stamp and current != self.previous:
            raise Trip("changed data at same timestamp")
        if stamp > self.stamp:
            self.advanced = self.last
        self.stamp, self.previous = stamp, current
        # A new label combination contributes its entire value, starting from zero.
        self.delta = {k: v - self.baseline[k] for k, v in totals(current).items()}
        print("scrape", stamp, "delta", self.delta, flush=True)
        return {k for k in FIELDS if self.delta[k] >= self.limits[k]}


def selftest():
    guard = Guard(dict.fromkeys(FIELDS, 1))
    print("Send authorized metered probes on the reviewer routes", flush=True)
    deadline = clock() + PROOF_SECONDS
    while clock() < deadline:
        time.sleep(POLL)
        hits = guard.check()
        if clock() >= deadline:
            break
        if hits == set(FIELDS) and all(guard.delta[r] for r in ROUTES):
            print("SELFTEST TRIP", *sorted(hits), STOP, flush=True)
            # Withhold one metric at the server. Only this specific failure is proof.
            try:
                guard.sample(omit_tokens=True)
            except Trip as exc:
                if str(exc) != "missing tokens series":
                    raise
                print("SELFTEST TRIP", exc, STOP, flush=True)
                guard.check()
                if clock() < deadline:
                    print("PASS live thresholds and counter failure", flush=True)
                    return
            break
    raise Trip("live proofs incomplete")


def watch(limits, finish):
    if finish.exists():
        raise Trip("stale finish file")
    guard = Guard(limits)
    print("ARMED Prometheus", flush=True)
    ending = None
    while True:
        time.sleep(POLL)
        if ending is None and finish.exists():
            ending = time.time()
        hits = guard.check()
        if hits:
            raise Trip("limit reached: " + ", ".join(sorted(hits)))
        if ending is not None and guard.stamp > ending:
            print("FINAL post-drain scrape", flush=True)
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--selftest-live", action="store_true")
    mode.add_argument("--finish-file", type=Path, help="touch after final drain")
    for field in FIELDS:
        parser.add_argument("--" + field, type=int, help="positive freeze-wide delta")
    args = parser.parse_args()
    limits = {k: getattr(args, k) for k in FIELDS}
    if args.finish_file and not all(v and v > 0 for v in limits.values()):
        parser.error("set positive --attempts, --tokens and --requests")
    try:
        if args.selftest_live:
            selftest()
        else:
            watch(limits, args.finish_file)
    except (Exception, KeyboardInterrupt) as exc:
        reason = str(exc) if isinstance(exc, Trip) else f"unreadable ({type(exc).__name__})"
        print(f"TRIP Prometheus {reason}\nSTOP BOTH HOSTS NOW\n{STOP}", flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
