"""Attended freeze-wide cap using raw router scrapes on the operator's Prometheus forward."""
import argparse
import http.client
import json
import math
import queue
import re
import threading
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode

from cap_alarm import trip
from cap_controls import MARKERS, advance, markers
from cap_journal import Journal, PROVIDERS, SKEW, Trip, plan, proof
from window_api import reviewer

STOP = "(cd ansible && ansible-playbook -i ../inventory/hosts.yml reviewers.yml -t reviewbot -e pr_reviewer_mode=off)"
ROUTES = {"pool-codex", "pool-claude"}
KINDS = {"claude": {"input", "output", "cached_input"},
         "codex": {"input", "output", "cached_input", "reasoning"}}
FIELDS = ("attempts", "tokens", "requests")
METRICS = {f"llm_router_{field}_total": field for field in FIELDS}
POLL = 5
MAX_GAP = 12
MAX_AGE = 45  # PodMonitor interval is 30s.
PROOF_SECONDS = 180
RESTARTS = "kube_pod_container_status_restarts_total"


def clock():
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.time()


def query(selector):
    # A range selector in an instant query returns the original scrape timestamps.
    params = urlencode({"query": selector + f"[{MAX_AGE}s]", "timeout": "4s"})
    conn = http.client.HTTPConnection("127.0.0.1", 9090, timeout=5)
    try:
        conn.request("GET", "/api/v1/query?" + params, headers={"User-Agent": "reviewer-prom/1.0 (dev-worker-3)"})
        response = conn.getresponse()
        if response.status != 200:
            raise Trip("Prometheus HTTP error")
        body = json.load(response)
    finally:
        conn.close()
    if (body.get("status") != "success" or body.get("warnings")
            or body["data"]["resultType"] != "matrix"):
        raise Trip("incomplete Prometheus response")
    return body["data"]["result"]


def bounded(deadline, read):
    # A socket timeout alone allows a response trickling in forever.
    result = queue.Queue()

    def worker():
        try:
            result.put(read())
        except Exception as exc:
            result.put(exc)

    if clock() >= deadline:
        raise Trip("MONITORING GAP")
    threading.Thread(target=worker, daemon=True).start()
    try:
        body = result.get(timeout=max(0, deadline - clock()))
    except queue.Empty:
        raise Trip("MONITORING GAP") from None
    if clock() > deadline:
        raise Trip("MONITORING GAP")
    if isinstance(body, Exception):
        raise body
    return body


def latest(series):
    stamp, raw = series["values"][-1]
    if (type(stamp) not in (int, float) or not math.isfinite(stamp)
            or not 0 <= time.time() - stamp <= MAX_AGE):
        raise Trip("stale or invalid scrape timestamp")
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]+", raw) or int(raw) >= 2**53:
        raise Trip("invalid counter")
    return stamp, int(raw)


def parse(series_list, accounts):
    counters = {}
    seen = {field: set() for field in FIELDS}
    scrape = None
    for series in series_list:
        labels = series["metric"]
        name = labels["__name__"]
        if (labels["job"] != "llm-router" or not labels["instance"] or not labels["pod"]
                or labels["namespace"] != "llm-router" or not all(isinstance(v, str) for v in labels.values())):
            raise Trip("invalid target")
        stamp, value = latest(series)
        source = (labels["instance"], labels["pod"], stamp)
        if name == "up":
            if scrape is not None or value != 1:
                raise Trip("ambiguous or failed router scrape")
            scrape = source
            continue
        field = METRICS.get(name)
        if not field:
            raise Trip("invalid series")
        if field == "requests" and labels["route"] not in ROUTES:
            continue
        account, provider = labels.get("account"), labels.get("provider")
        if account in accounts and accounts[account] != provider:
            raise Trip("wrong provider")
        if field == "requests":
            if account in accounts and labels["route"] == "pool-" + provider and labels["status"] == "complete":
                seen[field].add(account)
        elif not account or not provider:
            raise Trip("invalid accounting labels")
        elif field == "tokens":
            kind = labels["kind"]
            if kind not in KINDS["codex"]:
                raise Trip("invalid token kind")
            seen[field].add((account, kind))
        elif labels["outcome"] == "complete":
            seen[field].add(account)
        key = (field, tuple(sorted(labels.items())))
        if key in counters:
            raise Trip("duplicate series")
        counters[key] = (source, value)

    if scrape is None:
        raise Trip("missing router scrape")
    if any(source != scrape for source, _ in counters.values()):
        raise Trip("stale series or wrong target")
    for field in FIELDS:
        expected = ({(a, k) for a, p in accounts.items() for k in KINDS[p]} if field == "tokens" else set(accounts))
        if expected - seen[field]:
            raise Trip(f"missing {field} series")
    return scrape, {key: value for key, (_, value) in counters.items()}


def generation(pod):
    # The router container executes node directly. No process_start_time
    # series is exposed by this exporter. Pin the kube-state-metrics UID too.
    rows = query(RESTARTS + '{namespace="llm-router",container="router"}')
    if len(rows) != 1:
        raise Trip("missing or ambiguous router generation")
    labels = rows[0]["metric"]
    if (labels["__name__"] != RESTARTS or labels["namespace"] != "llm-router" or labels["container"] != "router"
            or labels["pod"] != pod or not labels["uid"]):
        raise Trip("wrong router generation")
    stamp, restarts = latest(rows[0])
    return (pod, labels["uid"], restarts), stamp


def deltas(current, baseline):
    totals = dict.fromkeys(FIELDS, 0)
    detail = Counter()
    for (field, labels), value in current.items():
        delta = value - baseline.get((field, labels), 0)
        totals[field] += delta
        tags = dict(labels)
        component = tags["route"] if field == "requests" else tags["kind"] if field == "tokens" else "attempts"
        detail[tags.get("account"), component] += delta
    return totals, detail


def reconcile(journals, stamp, detail, testing):
    # Only the scrape edge may be ambiguous. A call ending before that
    # edge must already be present. Never use foreign volume as proof.
    due, possible = Counter(), Counter()
    monitored = set()
    pending = False
    for journal in journals.values():
        monitored.update(journal.binding["accounts"])
        for c in journal.calls.values():
            if c.ended / 1000 > stamp + SKEW:
                pending = True
                continue
            expected = {(c.account, journal.binding["route"]): 1, (c.account, "attempts"): 1,
                        (c.account, "input"): c.input, (c.account, "output"): c.output,
                        (c.account, "cached_input"): c.cached_input, (c.account, "reasoning"): c.reasoning}
            if c.ended / 1000 < stamp - SKEW:
                due.update(expected)
            possible.update(expected)
    observed = Counter({k: n for k, n in detail.items() if testing or k[0] in monitored or k[1] in ROUTES})
    if not due <= observed <= possible:
        raise Trip("scrape and journal disagree")
    return not pending and due == observed == possible and not any(j.open for j in journals.values())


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


class LegacyDrain:
    """Check legacy replies against their own journal without a per-key allowance."""

    def __init__(self, host, binding):
        self.host = host
        self.journal = Journal(host, dict(binding, key=binding["legacy_key"]))
        self.base = self.previous = legacy(host)
        self.drained = False

    def poll(self, draining):
        if self.drained:
            self.journal.poll()
            if self.journal.open or len(self.journal.calls) != self.previous - self.base:
                raise Trip(f"{self.host} legacy activity after drain")
            return
        observed = legacy(self.host)
        self.journal.poll()
        calls = self.journal.calls
        served = observed - self.base
        # The textfile can trail a completion by its publication delay plus one poll.
        due = sum(c.ended <= (time.time() - 25 - MAX_GAP) * 1000 for c in calls.values())
        print(self.host, "legacy reviews", observed, "delta", served, "completed", len(calls), flush=True)
        if (observed < self.previous or not due <= served <= len(calls)
                or (draining and (served != len(calls) or self.journal.open))):
            raise Trip(f"STALE-COUNTER {self.host} legacy replies or drain disagree with journal")
        self.previous = observed
        self.drained = draining


def paused():
    for host in PROVIDERS:
        status = reviewer(host)
        if status["paused"] is not True or status["jobs"] != []:
            raise Trip(f"{host} still active at handoff")


class Guard:
    def __init__(self, limits, bindings, testing=False):
        self.limits = limits
        self.testing = testing
        self.accounts = {a: PROVIDERS[h] for h, row in bindings.items() for a in row["accounts"]}
        self.last = clock()

        def baseline():
            packaged = {h: Journal(h, b) for h, b in bindings.items()}
            drains = {} if testing else {h: LegacyDrain(h, b) for h, b in bindings.items()}
            return packaged, drains

        self.packaged, self.drains = bounded(self.last + MAX_GAP, baseline)
        self.journals = self.packaged | {f"legacy-{h}": d.journal for h, d in self.drains.items()}
        self.stamp, self.previous, self.process, self.restart_stamp = self.sample()
        self.baseline = self.previous
        self.reconcile_by = None
        self.advanced = self.last
        print("baseline", self.stamp, self.process, deltas(self.baseline, {})[0], "delta limits", limits, flush=True)

    def sample(self, omit_tokens=False, finishing=False, draining_legacy=False):
        def read():
            selector = '{job="llm-router",__name__=~"up|llm_router_(attempts|tokens|requests)_total"'
            if omit_tokens:
                selector += ',__name__!="llm_router_tokens_total"'
            (instance, pod, stamp), current = parse(query(selector + '}'), self.accounts)
            process, restart_stamp = generation(pod)
            for journal in self.packaged.values():
                journal.poll()
            for drain in self.drains.values():
                drain.poll(draining_legacy)
            if finishing:
                paused()
                if any(j.open for j in self.journals.values()):
                    raise Trip("requests open at handoff")
            return stamp, current, (instance, process), restart_stamp

        started = clock()
        result = bounded(self.last + MAX_GAP, read)
        self.last = started
        return result

    def check(self, finishing=False, draining_legacy=False):
        stamp, current, process, restart_stamp = self.sample(finishing=finishing, draining_legacy=draining_legacy)
        if process != self.process or restart_stamp < self.restart_stamp:
            raise Trip("router restart or stale generation")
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
        self.stamp, self.previous, self.restart_stamp = stamp, current, restart_stamp
        # A new label combination contributes its entire value, starting from zero.
        self.delta, detail = deltas(current, self.baseline)
        print("scrape", stamp, "delta", self.delta, "components", dict(+detail), flush=True)
        hits = {k for k in FIELDS if self.delta[k] >= self.limits[k]}
        if self.testing or not hits:
            self.settled = reconcile(self.journals, stamp, detail, self.testing)
            # New calls and fresh scrapes must not extend an unsettled run.
            if self.settled:
                self.reconcile_by = None
            elif self.reconcile_by is None:
                self.reconcile_by = self.last + MAX_AGE
            if self.reconcile_by is not None and clock() >= self.reconcile_by:
                raise Trip("reconciliation deadline exceeded")
        return hits


def selftest(bindings, ids):
    if ids.exists():
        raise Trip("stale probe file")
    guard = Guard(dict.fromkeys(FIELDS, 1), bindings, testing=True)
    print("Send isolated authorized probes on each serving account", flush=True)
    deadline = clock() + PROOF_SECONDS
    while clock() < deadline:
        time.sleep(POLL)
        hits = guard.check()
        if hits == set(FIELDS) and guard.settled and proof(guard.journals, ids):
            print("SELFTEST TRIP", *sorted(hits), STOP, flush=True)
            try:
                guard.sample(omit_tokens=True)
            except Trip as exc:
                if str(exc) != "missing tokens series":
                    raise
                print("SELFTEST TRIP", exc, STOP, flush=True)
                guard.check()
                if clock() < deadline and guard.settled and proof(guard.journals, ids):
                    print("PASS live thresholds and counter failure", flush=True)
                    return
            break
    raise Trip("live proofs incomplete")


def watch(limits, finish, bindings):
    index = markers(finish.parent, finish)
    if index:
        raise Trip("stale activation files")
    guard = Guard(limits, bindings)
    print("ARMED Prometheus", flush=True)
    print("HEARTBEAT prom", time.time(), "legacy", flush=True)
    ending = None
    while True:
        time.sleep(POLL)
        index = advance(index, markers(finish.parent, finish))
        phase = MARKERS[index - 1] if index else "legacy"
        if ending is None and phase == "finish":
            ending = time.time()
        hits = guard.check(finishing=ending is not None, draining_legacy=phase == "legacy.drained")
        if hits:
            raise Trip("limit reached: " + ", ".join(sorted(hits)))
        print("HEARTBEAT prom", time.time(), phase, flush=True)
        if ending is not None and min(guard.stamp, guard.restart_stamp) > ending + SKEW and guard.settled:
            print("FINAL post-drain scrape", flush=True)
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--selftest-live", type=Path, metavar="PROBE_IDS")
    mode.add_argument("--finish-file", type=Path, help="final marker in the ordered controls directory")
    for field in FIELDS:
        parser.add_argument("--" + field, type=int, help="positive freeze-wide delta")
    args = parser.parse_args()
    limits = {k: getattr(args, k) for k in FIELDS}
    if args.finish_file and not all(v and v > 0 for v in limits.values()):
        parser.error("set positive --attempts, --tokens and --requests")
    try:
        bindings = plan(args.plan)
        if args.selftest_live:
            selftest(bindings, args.selftest_live)
        else:
            watch(limits, args.finish_file, bindings)
    except (Exception, KeyboardInterrupt) as exc:
        reason = str(exc) if isinstance(exc, Trip) else f"unreadable ({type(exc).__name__})"
        return trip(f"Prometheus {reason}\nSTOP BOTH HOSTS NOW\n{STOP}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
