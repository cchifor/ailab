#!/usr/bin/env python3
"""The heat guard of the Relay agent VM Jobs (relay#1051): may a VM start on this Proxmox host, may it keep running.

    guard = HeatGuard(prometheus_url, node, open_stops(data, acknowledged))
    guard.may_start()                      # before the VM is started
    guard.may_continue()                   # while it runs
    enforce(guard, stop, record)           # may_continue(), and on a no record(decision) and stop(decision)
    watch(guard, running, stop, record)    # enforce() on an interval until the VM is done or was stopped

Standard library only. It reads the in-cluster Prometheus and nothing else: it holds no credential, makes no Proxmox
or Kubernetes call and prints nothing. The caller owns the start, the power-off and the ConfigMap.

THE LIMITS are the estate operator's (2026-12-25), for ai-node3:
  start   refused at an APU average of 88 C or more over 5 minutes, or with a CPU fan above the 60 % level
  stop    on any of: an APU average of 95 C or more over 5 minutes; a CPU fan at 100 % for 5 minutes; any NVMe sensor
          at 90 C or more; the NVMe composite above 86 C for 5 minutes. A start is refused on these too.
kubernetes/apps/infrastructure/monitoring/relay-agent-host-heat-rules.yaml alerts on the same four stop limits, so that
somebody hears of them when no Job is alive to look.

MISSING IS NOT COOL. Every metric below has to be read, and to be recent. If one cannot, a start is refused; while a VM
runs that is let through for MAX_BLIND_SECONDS, and then the VM is stopped. A limit that is passed by what CAN be read
stops the VM at once. A series with one sample that is no reading is a gap, and proves no mean and no "for 5 minutes"; its
good samples still count for the limit that one sample passes.

A STOP IS FINAL. It is recorded (stop_record) in a ConfigMap before the VM is powered off, and every later run refuses
(open_stops) until a reviewed commit names that record as acknowledged. Nothing resumes by itself. A record that was
deleted and made again empty would clear every stop: lost_record finds it, and it counts as a stop of its own. It finds it
by its neighbour, which Flux made in the same apply. When BOTH are made again together, because their namespace was deleted,
nothing here sees it, and the recorded stops are gone. The pull request that removes it names the open stops, and the one that
brings it back is not merged before the estate operator has cleared them. The Flux unit of the Jobs leaves the record when it
goes (`prune: disabled`). The limits themselves hold for every new VM either way.

A REFUSED START IS NOTHING SPECIAL. The EC and the APU read 84 C at busy hours, four degrees below the start limit: the
Jobs ask again at their next scheduled run, without a commit. No limit is raised for it.

THE METRICS, all of job proxmox-node (kubernetes/apps/infrastructure/monitoring/proxmox-node.yaml, every 30 s):
  node_hwmon_temp_celsius       Tctl (sensor temp1 of the chip that node_hwmon_chip_names calls k10temp), and every
                                sensor of the NVMe drives (chip nvme_*; temp1 is the composite, temp2 the controller).
                                temp1 and temp2 are what says that a drive is read at all. temp3 of ai-node3's drive
                                stood at 76.9 C for a week: it is held to the 90 C like the others, and proves nothing
  ec_temp_celsius               the EC's temperature. The APU average is the higher of its mean and Tctl's.
  ec_fan_level{fan}             0 to 5, in steps of 20 %; fans 1 and 2 are the CPU fans
  node_textfile_mtime_seconds   when ec_fan.prom was written. The two ec_ metrics are read from that file, and
                                node_exporter goes on serving an old file with a new scrape time: a sample whose file
                                was old at the scrape does not count.
  node_uname_info               ties the node's name to its scrape address, so that no address is configured here
"""
from __future__ import annotations

import calendar
import dataclasses
import http.client
import json
import math
import re
import time
import urllib.parse

# --- the operator's limits ---------------------------------------------------------------------------------------

# The hosts they were set for. A VM of this work is started nowhere else: the alerts watch no other host either.
NODES = ("ai-node3",)

# At or above, as the mean of the window. The fan governor's own first step up is an average of 88 C too
# (ansible/roles/pve_ec_fan/defaults/main.yml, pve_ec_fan_governor_up).
START_APU_CELSIUS = 88.0
# Above. Level 3 is 60 %.
START_FAN_LEVEL = 3
# At or above, as the mean of the window. The processor throttles itself at Tctl 100 C.
STOP_APU_CELSIUS = 95.0
# In every sample of the window. A momentary 98 C alone puts the fans here, and the governor holds them for 180 s, which
# is less than the window.
FULL_FAN_LEVEL = 5
# At or above, any sensor, ONE sample; no duration was given. On ai-node3, in the seven days before 2026-12-26: the
# controller sensor (temp2) at most 84.9 C, temp1 and temp4 at most 54.9 C, temp3 a flat 76.9 C (a stuck reading). Older
# records are higher (control-plane-storage-rules.yaml: temp2 at 82-92 C at rest, 2026-10-07), so the drive's load alone
# can reach this limit. The operator keeps it at 90 C for every sensor.
STOP_NVME_CELSIUS = 90.0
# Above, in every sample of the window. 86 C is the drive's own warning threshold (WCTEMP).
STOP_NVME_COMPOSITE_CELSIUS = 86.0
WINDOW_SECONDS = 300

# --- how it is read ------------------------------------------------------------------------------------------------

# The interval of the ServiceMonitor proxmox-node: the window holds ten scrapes, and asking more often returns the same.
SCRAPE_SECONDS = 30
POLL_SECONDS = 30
# To start: eight of the ten, so that two missed scrapes are not a refusal.
START_SAMPLES = 8
# While running: four (two minutes), so that a VM is judged again soon after a gap.
RUNNING_SAMPLES = 4
# "For 5 minutes" is every sample of the window, first to last at least this far apart: ten scrapes span 270 s, and one
# may be missing at an end. A few samples after a gap are not five minutes.
HELD_SECONDS = 240
# Three scrape intervals: the newest sample is normally up to 30 s old, and two missed scrapes are not yet a gap.
MAX_AGE_SECONDS = 90
# ec-fan-textfile.timer writes ec_fan.prom every 30 s: two missed runs are let through. With the line above, a fan level
# or an EC temperature is at most three minutes old.
MAX_FILE_AGE_SECONDS = 90
# Nothing is from the future. One scrape interval of difference between two clocks is let through; more would make the
# ages above meaningless.
MAX_SKEW_SECONDS = 30
# The length of the window: after that, no sample of the last complete reading is left in it. It is meant to ride out a
# restart of the Prometheus pod (one replica; how long its restart takes here is not recorded).
MAX_BLIND_SECONDS = 300
# What a temperature can be. The hosts never cooled below 55 C in a day (role defaults); a sensor that failed reads 0.
PLAUSIBLE_CELSIUS = (10.0, 120.0)
# Two requests per look; a slow answer must not eat the interval.
FETCH_TIMEOUT_SECONDS = 10.0
# Some fifty small series; anything near this is not what was asked for.
MAX_RESPONSE_BYTES = 1024 * 1024
# A record or a power-off that fails is tried again; then the caller hears it.
STOP_ATTEMPTS = 3
STOP_RETRY_SECONDS = 10

JOB = "proxmox-node"
CHIP_NAME = "k10temp"
EC_FILE = "ec_fan.prom"
CPU_FANS = ("1", "2")
COMPOSITE = "temp1"
# Each host has one NVMe. Its composite and its controller sensor must be there and be recent, whatever temp3 answers;
# whatever else the drives report is judged as well.
NVME_REQUIRED = (("nvme_nvme0", "temp1"), ("nvme_nvme0", "temp2"))
TEMPERATURE, EC, FAN, WRITTEN = ("node_hwmon_temp_celsius", "ec_temp_celsius", "ec_fan_level",
                                 "node_textfile_mtime_seconds")
NODE = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
# They come from an answer and go into the next query or a log line: only what cannot end a quoted PromQL string.
LABEL = re.compile(r"[A-Za-z0-9_.:\[\]-]{1,128}")
JOB_WORD = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
STOP_ID = re.compile(r"heat-[0-9]{8}t[0-9]{6}z-[a-z0-9-]{1,32}")
OPEN_STOP = "heat_stop_open"
# Flux makes the record and the Jobs' result objects in one apply, seconds apart. One that is this much younger than such a
# neighbour was deleted and made again.
RECORD_SLACK_SECONDS = 600
KUBE_TIME = "%Y-%m-%dT%H:%M:%SZ"


@dataclasses.dataclass(frozen=True)
class Decision:
    """`go`: the VM may start, or may keep running. `reasons` are words of this file, safe to log:

    host_hot, fans_high                      a start limit
    host_overheated, fans_full,
    nvme_sensor_hot, nvme_composite_hot      a stop limit
    heat_stop_open                           an earlier stop is recorded and not acknowledged
    metrics_unreachable                      no answer, or not a 200
    metrics_missing, metrics_malformed, metrics_ambiguous, metrics_stale, metrics_clock_skew, metrics_too_few
                                             followed by `:` and the metric where it is one of them
    wrong_host                               a series of another host or job

    While a VM runs, `go` with one of the last two kinds is a gap that is still tolerated; `blind_seconds` says how long
    it has lasted. `at` is when the decision was made, in Unix time.
    """

    go: bool
    reasons: tuple
    at: float
    values: dict = dataclasses.field(default_factory=dict)
    blind_seconds: int | None = None

    def fields(self):
        """For a log line: the words and the numbers."""
        out = {"go": self.go, "reasons": list(self.reasons), **self.values}
        return out if self.blind_seconds is None else {**out, "blind_seconds": self.blind_seconds}


@dataclasses.dataclass(frozen=True)
class Look:
    """What one reading found. `problems` is empty only when every metric was read."""

    problems: tuple
    apu: float | None = None  # the higher of the two means
    fan_level: float | None = None  # the higher of the CPU fans, now
    fans_full: bool = False
    nvme_peak: float | None = None  # any sensor, anywhere in the window
    composite: float | None = None  # the hottest drive's, now
    composite_held: bool = False

    def tripped(self):
        """The stop limits that what could be read has passed."""
        return tuple(word for word, passed in (
            ("host_overheated", self.apu is not None and self.apu >= STOP_APU_CELSIUS),
            ("fans_full", self.fans_full),
            ("nvme_sensor_hot", self.nvme_peak is not None and self.nvme_peak >= STOP_NVME_CELSIUS),
            ("nvme_composite_hot", self.composite_held)) if passed)

    def values(self):
        found = {"apu_average_celsius": self.apu, "cpu_fan_level": self.fan_level,
                 "nvme_peak_celsius": self.nvme_peak, "nvme_composite_celsius": self.composite}
        return {key: round(value, 1) for key, value in found.items() if value is not None}


class Unreadable(Exception):
    """Nothing at all could be read; the message is the reason."""


def http_fetch(url, timeout=FETCH_TIMEOUT_SECONDS):
    """The body of a 200, or an exception. A fresh direct connection: no proxy, no redirect, no credential."""
    parsed = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    try:
        connection.request("GET", parsed.path + "?" + parsed.query,
                           headers={"Accept": "application/json", "User-Agent": "relay-agent-host-heat/1"})
        response = connection.getresponse()
        if response.status != 200:
            raise OSError("not a 200")
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    finally:
        connection.close()
    if len(raw) > MAX_RESPONSE_BYTES:
        raise OSError("too large")
    return raw


# --- samples -------------------------------------------------------------------------------------------------------


def _sample(pair, low, high):
    """(time, value), or None when it is not a number between `low` and `high`."""
    if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[1], str):
        return None
    if isinstance(pair[0], bool) or not isinstance(pair[0], (int, float)):
        return None
    try:
        at, value = float(pair[0]), float(pair[1])
    except (ValueError, OverflowError):
        return None
    # NaN is between nothing.
    return (at, value) if math.isfinite(at) and low <= value <= high else None


def _samples(row, low, high):
    """([(time, value)], sound) of a series: what is a sample, and whether all of it is, each later than the one before."""
    pairs = row.get("values")
    found = [_sample(pair, low, high) for pair in (pairs if isinstance(pairs, list) else [None])]
    good = [sample for sample in found if sample is not None]
    return good, len(good) == len(found) and all(a[0] < b[0] for a, b in zip(good, good[1:]))


def _mean(samples):
    return sum(value for _, value in samples) / len(samples) if len(samples) >= RUNNING_SAMPLES else None


def _held(samples, test):
    return bool(samples) and samples[-1][0] - samples[0][0] >= HELD_SECONDS and all(test(v) for _, v in samples)


class HeatGuard:
    """One node, one VM. `stops` are the recorded stops nobody has acknowledged (open_stops): with one, every answer is
    no. `fetch(url)` returns the body of a 200 or raises; `clock` has time(), monotonic() and sleep(), as the time
    module does."""

    def __init__(self, prometheus_url, node, stops, fetch=http_fetch, clock=time):
        parsed = urllib.parse.urlsplit(prometheus_url)
        if (parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ValueError("prometheus_url: a plain http URL of the in-cluster Prometheus")
        if not isinstance(node, str) or not NODE.fullmatch(node):
            raise ValueError("node: the name of a Proxmox node")
        self.url, self.node, self.stops = prometheus_url.rstrip("/"), node, tuple(stops)
        self.fetch, self.clock = fetch, clock
        self._last = None  # the last decision about the running VM
        self._looked_at = None  # when it was made
        self._good_at = None  # when everything could last be read

    # --- reading ---

    def _query(self, query, kind):
        """The rows of one instant query, each with a dict of labels."""
        try:
            raw = self.fetch(self.url + "/api/v1/query?" + urllib.parse.urlencode({"query": query}))
        except Exception:  # an injected fetch may raise anything, and none of it is a temperature
            raise Unreadable("metrics_unreachable") from None
        try:
            document = json.loads(raw)
            data = document["data"]
            rows = data["result"]
            sound = (document["status"] == "success" and data["resultType"] == kind and isinstance(rows, list)
                     and all(isinstance(row["metric"], dict) and all(isinstance(v, str) for v in row["metric"].values())
                             for row in rows))
        except (ValueError, KeyError, TypeError, RecursionError):
            sound = False
        if not sound:
            raise Unreadable("metrics_malformed")
        return rows

    def _processor(self):
        """(instance, chip) of the node's processor sensor. Chip ids are PCI paths; the name is what is stable."""
        rows = self._query(
            f'node_hwmon_chip_names{{job="{JOB}",chip_name="{CHIP_NAME}"}} * on(instance) group_left(nodename) '
            f'node_uname_info{{job="{JOB}",nodename="{self.node}"}}', "vector")
        if len(rows) != 1:
            raise Unreadable(("metrics_ambiguous:" if rows else "metrics_missing:") + CHIP_NAME)
        labels = rows[0]["metric"]
        if (labels.get("nodename"), labels.get("chip_name")) != (self.node, CHIP_NAME):
            raise Unreadable("wrong_host")
        instance, chip = labels.get("instance"), labels.get("chip")
        if not all(isinstance(value, str) and LABEL.fullmatch(value) for value in (instance, chip)):
            raise Unreadable("metrics_malformed:" + CHIP_NAME)
        return instance, chip

    def _series(self):
        """(chip of the processor, {(metric, labels that matter): rows}), all of one answer: series of one scrape carry
        the same time, which is what pairs a reading with the age of its file."""
        instance, processor = self._processor()
        # Raw samples and not avg_over_time(): they bring their own times, so their age and number are judged here.
        rows = self._query(f'{{__name__=~"{"|".join((TEMPERATURE, EC, FAN, WRITTEN))}",job="{JOB}",'
                           f'instance="{instance}"}}[{WINDOW_SECONDS}s]', "matrix")
        series = {}
        for row in rows:
            labels = row["metric"]
            if (labels.get("job"), labels.get("instance")) != (JOB, instance):
                raise Unreadable("wrong_host")
            name = labels.get("__name__")
            key = {TEMPERATURE: (name, labels.get("chip"), labels.get("sensor")), EC: (name,),
                   FAN: (name, labels.get("fan")),
                   WRITTEN: (name, labels.get("file", "").rsplit("/", 1)[-1])}.get(name)
            if key is not None:
                series.setdefault(key, []).append(row)
        return processor, series

    def look(self, least):
        """Everything, judged from at least `least` samples each."""
        try:
            processor, series = self._series()
        except Unreadable as problem:
            return Look((str(problem),))
        problems, now = [], self.clock.time()
        torn = {}  # the good samples of a series that has a bad one

        def read(key, name, low, high, written=None):
            """The samples of one series; what is wrong with it becomes a problem."""
            rows, word, samples = series.get(key, []), None, []
            if len(rows) != 1:
                word = "metrics_ambiguous" if rows else "metrics_missing"
            else:
                samples, sound = _samples(rows[0], low, high)
                if not sound:
                    torn[name] = samples
                    word, samples = "metrics_malformed", []
            if written is not None:
                samples = [(at, value) for at, value in samples
                           if at in written and -MAX_SKEW_SECONDS <= at - written[at] <= MAX_FILE_AGE_SECONDS]
            if word is None:
                age = now - samples[-1][0] if samples else math.inf
                if age < -MAX_SKEW_SECONDS:
                    word = "metrics_clock_skew"
                elif age > MAX_AGE_SECONDS:
                    word = "metrics_stale"
                # Enough of them, spread as `least` scrapes are: a shorter interval must not shorten the mean.
                elif len(samples) < least or samples[-1][0] - samples[0][0] < 0.9 * (least - 1) * SCRAPE_SECONDS:
                    word = "metrics_too_few"
            if word is not None:
                problems.append(f"{word}:{name}")
            return samples

        tctl = read((TEMPERATURE, processor, "temp1"), "tctl", *PLAUSIBLE_CELSIUS)
        written = dict(read((WRITTEN, EC_FILE), WRITTEN, 0.0, math.inf))
        ec = read((EC,), EC, *PLAUSIBLE_CELSIUS, written=written)
        fans = [read((FAN, fan), f"{FAN}/{fan}", 0.0, 5.0, written=written) for fan in CPU_FANS]
        drives = {key[1:] for key in series if key[0] == TEMPERATURE and str(key[1]).startswith("nvme_")}
        nvme = {}
        for chip, sensor in sorted(drives | set(NVME_REQUIRED), key=str):
            if not all(isinstance(value, str) and LABEL.fullmatch(value) for value in (chip, sensor)):
                problems.append("metrics_malformed:nvme")
                continue
            nvme[chip, sensor] = read((TEMPERATURE, chip, sensor), f"{chip}/{sensor}", *PLAUSIBLE_CELSIUS)
        peaks = [*nvme.values(), *(torn.get(f"{chip}/{sensor}", []) for chip, sensor in nvme)]
        composites = [samples for (_, sensor), samples in nvme.items() if sensor == COMPOSITE and samples]
        return Look(
            tuple(problems),
            apu=max((mean for mean in (_mean(ec), _mean(tctl)) if mean is not None), default=None),
            fan_level=max((samples[-1][1] for samples in fans if samples), default=None),
            fans_full=any(_held(samples, lambda level: level >= FULL_FAN_LEVEL) for samples in fans),
            nvme_peak=max((value for samples in peaks for _, value in samples), default=None),
            composite=max((samples[-1][1] for samples in composites), default=None),
            composite_held=any(_held(samples, lambda value: value > STOP_NVME_COMPOSITE_CELSIUS)
                               for samples in composites))

    # --- deciding ---

    def _open(self):
        return Decision(False, (OPEN_STOP,), self.clock.time(), {"stops": list(self.stops)})

    def may_start(self):
        """Asked right before the VM is started; every call reads again. After a stop it repeats that stop."""
        if self.stops:
            return self._open()
        if self._last is not None and not self._last.go:
            return self._last
        self._last = self._looked_at = self._good_at = None
        look = self.look(START_SAMPLES)
        reasons = tuple(word for word, passed in (
            ("host_hot", look.apu is not None and look.apu >= START_APU_CELSIUS),
            ("fans_high", look.fan_level is not None and look.fan_level > START_FAN_LEVEL)) if passed)
        reasons += look.tripped() + look.problems
        if not reasons:
            self._good_at = self.clock.monotonic()
        return Decision(not reasons, reasons, self.clock.time(), look.values())

    def may_continue(self):
        """Asked as often as the caller likes while the VM runs; it reads once per POLL_SECONDS and repeats its last
        answer in between. A no stays a no.

        A gap is counted from the last complete reading, or from the first call for a VM that was running already.
        """
        if self.stops:
            return self._open()
        now = self.clock.monotonic()
        if self._last is not None and (not self._last.go or now - self._looked_at < POLL_SECONDS):
            return self._last
        if self._good_at is None:
            self._good_at = now
        self._looked_at = now
        look = self.look(RUNNING_SAMPLES)
        tripped = look.tripped()
        if look.problems:
            blind = self.clock.monotonic() - self._good_at
            go = not tripped and blind < MAX_BLIND_SECONDS
            self._last = Decision(go, tripped + look.problems, self.clock.time(), look.values(), round(blind))
        else:
            self._good_at = self.clock.monotonic()
            self._last = Decision(not tripped, tripped, self.clock.time(), look.values())
        return self._last


# --- the record of a stop --------------------------------------------------------------------------------------------
#
# One ConfigMap that Flux makes once, empty, and never writes again; one key per stop. The acknowledgement is a list of
# these ids in the Jobs' committed configuration, so it takes a reviewed commit, and it clears exactly the stops it
# names: the next stop has another id.


def stop_record(decision, node, job, run, vm):
    """(key, text) to add to the ConfigMap. The same decision gives the same key, so writing it twice is one record.
    `vm` is the marker word of the VM's description, which names what it was built from."""
    if decision.go or not JOB_WORD.fullmatch(job):
        raise ValueError("a stop record needs a stop and the name of a job")
    at = time.gmtime(decision.at)
    key = time.strftime("heat-%Y%m%dt%H%M%Sz-", at) + job
    return key, json.dumps({"version": 1, "stopped_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", at), "node": node,
                            "job": job, "run": run, "vm": vm, **decision.fields()}, sort_keys=True)


def open_stops(data, acknowledged):
    """The recorded stops that the committed list does not name, oldest first. Any key counts, whatever its value."""
    if not isinstance(acknowledged, list) or not all(isinstance(i, str) and STOP_ID.fullmatch(i) for i in acknowledged):
        raise ValueError("acknowledged: a list of the ids of recorded stops")
    if not isinstance(data, dict):
        raise ValueError("data: the data of the ConfigMap")
    return tuple(sorted(str(key) for key in data if key not in acknowledged))


def lost_record(created, neighbour_created):
    """The id of the stop that a record made again stands for, or None. The two are `metadata.creationTimestamp` of the
    record and of a ConfigMap that Flux made in the same apply. Nobody can say what the lost record held, so it counts as
    an open stop until a reviewed commit acknowledges this id; the next loss has another one. Not seen: a record and a
    neighbour that were made again together."""
    try:
        at, beside = (calendar.timegm(time.strptime(value, KUBE_TIME)) for value in (created, neighbour_created))
    except (TypeError, ValueError):
        raise ValueError("creationTimestamp: a time of the Kubernetes API") from None
    if at - beside <= RECORD_SLACK_SECONDS:
        return None
    return time.strftime("heat-%Y%m%dt%H%M%Sz-record-lost", time.gmtime(at))


def was_stopped(data, vm):
    """Whether a recorded stop, acknowledged or not, was of this VM. A record that cannot be read counts as one."""
    for text in data.values():
        try:
            if json.loads(text)["vm"] == vm:
                return True
        except (ValueError, KeyError, TypeError):
            return True
    return False


# --- for the caller's loop -----------------------------------------------------------------------------------------


def enforce(guard, stop, record, clock=time):
    """One look at a running VM. On a no, `record(decision)` and then `stop(decision)` are called, each again if it
    raises. What still fails at the last attempt is raised: the VM may be running, or its stop may not be on record.
    Returns the decision.

    The record comes first: a process that dies during the power-off must not leave a stop nobody knows of. It must be
    quick for the same reason; one that fails does not hold the power-off back. A VM that runs in spite of an open stop
    is powered off without a second record.

    After a decision with `go` false the caller ends its run: a VM that heat stopped did not power off by itself.
    """
    decision = guard.may_continue()
    if decision.go:
        return decision
    steps = [stop] if decision.reasons == (OPEN_STOP,) else [record, stop]
    for attempt in range(1, STOP_ATTEMPTS + 1):
        failed, error = [], None
        for step in steps:
            try:
                step(decision)
            except Exception as problem:
                failed.append(step)
                error = problem
        if not failed:
            return decision
        if attempt == STOP_ATTEMPTS:
            raise error
        steps = failed
        clock.sleep(STOP_RETRY_SECONDS)


def watch(guard, running, stop, record, clock=time):
    """Blocks while `running()` is true. Returns None when the VM ended by itself, or the decision it was stopped
    for."""
    while running():
        decision = enforce(guard, stop, record, clock)
        if not decision.go:
            return decision
        clock.sleep(POLL_SECONDS)
    return None
