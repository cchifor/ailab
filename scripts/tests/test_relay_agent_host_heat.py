"""The heat guard of the Relay agent VM Jobs, kubernetes/apps/relay-agent-jobs/relay_agent_host_heat.py (relay#1051).

    python3 -m unittest scripts.tests.test_relay_agent_host_heat -v

A fake Prometheus answers the guard's two queries from a whole host's worth of series on a clock that only the test
moves; for the HTTP side it is served on 127.0.0.1. It talks to nothing else: no Prometheus, no cluster, no host. The
alerts on the same limits have their own fixtures (monitoring/relay-agent-host-heat-rules.test.yaml, promtool).
"""
import ast
import http.server
import json
import pathlib
import re
import sys
import threading
import unittest
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "kubernetes/apps/relay-agent-jobs/relay_agent_host_heat.py"
FAN_ROLE = ROOT / "ansible/roles/pve_ec_fan"
MONITORING = ROOT / "kubernetes/apps/infrastructure/monitoring"
sys.path.insert(0, str(SCRIPT.parent))
import relay_agent_host_heat as heat  # noqa: E402

URL = "http://prometheus.invalid:9090"
NODE = "node-c"
CHIP = "pci0000:00_0000:00_18_3"
FILE = "/var/lib/prometheus/node-exporter/ec_fan.prom"
STEP = heat.SCRAPE_SECONDS
# Ten scrapes under CI: two peaks at the 97-98 C the runbook calls normal, mean 84.3 C.
CI_TRACE = [80, 82, 97, 84, 78, 98, 83, 81, 79, 81]

TCTL = ("node_hwmon_temp_celsius", CHIP, "temp1")
EC = ("ec_temp_celsius",)
FAN1, FAN2 = ("ec_fan_level", "1"), ("ec_fan_level", "2")
WRITTEN = ("node_textfile_mtime_seconds", FILE)
COMPOSITE, CONTROLLER, SENSOR2 = (("node_hwmon_temp_celsius", "nvme_nvme0", f"temp{n}") for n in (1, 2, 3))
LABELS = {"node_hwmon_temp_celsius": ("chip", "sensor"), "ec_temp_celsius": (), "ec_fan_level": ("fan",),
          "node_textfile_mtime_seconds": ("file",)}


class Clock:
    """Wall and monotonic time that move only when somebody sleeps."""

    def __init__(self):
        self.wall, self.up = 1_800_000_000.0, 5_000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.up

    def sleep(self, seconds):
        self.wall += seconds
        self.up += seconds


def busy_host():
    """What a host under ordinary CI load serves: every series the guard needs, and others beside them. A value is a
    number or a function of the scrape's time; None is a scrape without the series."""
    return {
        TCTL: 84.125, EC: 83, FAN1: 2, FAN2: 2, ("ec_fan_level", "3"): 5,
        COMPOSITE: 45.85, CONTROLLER: 77.85, SENSOR2: 60.85,
        WRITTEN: lambda at: at - 17.25,
        ("node_textfile_mtime_seconds", "/var/lib/prometheus/node-exporter/nvme.prom"): lambda at: at - 5000,
        ("node_hwmon_temp_celsius", "pci0000:c5_0000:c5_00_0", "temp1"): 99,  # another chip: the GPU, a NIC
        ("node_hwmon_temp_celsius", CHIP, "temp3"): 99,
        ("node_hwmon_temp_celsius", "thermal_thermal_zone0", "temp1"): -273,
    }


class Prometheus:
    """Answers the two queries as a server would: it selects by the labels IN the query and by its own clock."""

    IDENTITY = re.compile(r'^node_hwmon_chip_names\{job="proxmox-node",chip_name="k10temp"\} \* on\(instance\) '
                          r'group_left\(nodename\) node_uname_info\{job="proxmox-node",nodename="([^"]+)"\}$')
    RANGE = re.compile(r'^\{__name__=~"([a-z_|]+)",job="proxmox-node",instance="([^"]+)"\}\[(\d+)s\]$')

    def __init__(self, clock):
        self.clock = clock
        self.hosts = {}  # nodename -> series
        self.lost = []  # (from, to): scrapes that did not happen
        self.down = False
        self.queries = []
        self.change = lambda kind, document: document  # what a broken server makes of a good answer

    def samples(self, value, window):
        now = self.clock.time()
        first = int((now - window) // STEP + 1) * STEP
        found = [(at, value(at) if callable(value) else value) for at in range(first, int(now) + 1, STEP)
                 if not any(start <= at < end for start, end in self.lost)]
        return [[float(at), str(v)] for at, v in found if v is not None]

    def answer(self, query):
        self.queries.append(query)
        identity, ranged = self.IDENTITY.match(query), self.RANGE.match(query)
        rows = []
        if identity:
            kind = "vector"
            if identity[1] in self.hosts:
                rows = [{"metric": {"job": "proxmox-node", "instance": identity[1] + ".invalid:9100", "chip": CHIP,
                                    "chip_name": "k10temp", "nodename": identity[1]},
                         "value": [self.clock.time(), "1"]}]
        elif ranged:
            kind = "matrix"
            for (name, *labels), value in self.hosts[ranged[2].split(".")[0]].items():
                values = self.samples(value, int(ranged[3]))
                if name in ranged[1].split("|") and values:
                    rows.append({"metric": {"__name__": name, "job": "proxmox-node", "instance": ranged[2],
                                            **dict(zip(LABELS[name], labels))}, "values": values})
        else:
            raise AssertionError("a query this module does not make: " + query)
        return self.change(kind, {"status": "success", "data": {"resultType": kind, "result": rows}})

    def fetch(self, url):
        if self.down:
            raise ConnectionRefusedError
        base, _, encoded = url.partition("/api/v1/query?")
        assert base == URL, url
        ((name, query),) = urllib.parse.parse_qsl(encoded)
        assert name == "query"
        document = self.answer(query)
        return document if isinstance(document, bytes) else json.dumps(document).encode()


class Case(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.start = self.clock.time()
        self.prometheus = Prometheus(self.clock)
        self.host = self.prometheus.hosts[NODE] = busy_host()
        self.guard = self.new_guard()
        self.calls = []

    def new_guard(self, stops=()):
        return heat.HeatGuard(URL, NODE, stops, self.prometheus.fetch, self.clock)

    def trace(self, values):
        """The values, one per scrape, the last one now; before them the first, after them again from the start."""
        last = int(self.clock.time() // STEP)

        def value(at):
            index = int(at // STEP) - last + len(values) - 1
            return values[0] if index < 0 else values[index % len(values)]
        return value

    def refused(self, *reasons, guard=None):
        decision = (guard or self.guard).may_start()
        self.assertEqual((decision.go, decision.reasons), (False, reasons))
        return decision

    def starts(self):
        decision = self.guard.may_start()
        self.assertEqual((decision.go, decision.reasons), (True, ()))
        return decision

    def stopped(self, *reasons):
        """A new look at a running VM says stop, for these reasons."""
        decision = self.new_guard().may_continue()
        self.assertEqual((decision.go, decision.reasons), (False, reasons))
        return decision

    def runs(self):
        decision = self.new_guard().may_continue()
        self.assertEqual((decision.go, decision.reasons, decision.blind_seconds), (True, (), None))

    def running(self, seconds):
        end = self.clock.monotonic() + seconds
        return lambda: self.clock.monotonic() < end

    def stop(self, decision):
        self.calls.append("stop")

    def record(self, decision):
        self.calls.append("record")

    def watch(self, seconds, stop=None, record=None):
        return heat.watch(self.guard, self.running(seconds), stop or self.stop, record or self.record, self.clock)


class StartLimits(Case):
    def test_a_busy_host_may_start(self):
        self.assertEqual(self.starts().values, {"apu_average_celsius": 84.1, "cpu_fan_level": 2.0,
                                                "nvme_peak_celsius": 77.8, "nvme_composite_celsius": 45.9})

    def test_the_normal_peaks_of_ci_do_not_refuse_a_start(self):
        self.host[TCTL] = self.trace(CI_TRACE)
        self.host[EC] = self.trace([v - 1 for v in CI_TRACE])
        self.assertEqual(self.starts().values["apu_average_celsius"], 84.3)

    def test_the_apu_average_just_below_and_at_88(self):
        self.host[TCTL] = self.trace([87] * 5 + [88.8] * 5)
        self.assertEqual(self.starts().values["apu_average_celsius"], 87.9)
        self.host[TCTL] = self.trace([87] * 5 + [89] * 5)
        self.assertEqual(self.refused("host_hot").values["apu_average_celsius"], 88.0)

    def test_the_higher_of_the_ec_and_tctl_counts(self):
        self.host.update({TCTL: 70, EC: 87})
        self.starts()
        self.host[EC] = 88
        self.refused("host_hot")
        self.host.update({TCTL: 88, EC: 70})
        self.refused("host_hot")

    def test_a_cpu_fan_at_and_above_the_60_percent_level(self):
        for fan in (FAN1, FAN2):
            with self.subTest(fan):
                self.host.update({FAN1: 3, FAN2: 3})
                self.starts()
                self.host[fan] = self.trace([3] * 9 + [4])
                self.assertEqual(self.refused("fans_high").values["cpu_fan_level"], 4.0)

    def test_a_fan_that_came_down_again_does_not_refuse(self):
        self.host[FAN1] = self.trace([5] * 9 + [3])
        self.starts()

    def test_the_small_system_fan_does_not_count(self):
        self.assertEqual(self.host["ec_fan_level", "3"], 5)
        self.starts()

    def test_a_stop_limit_refuses_a_start_too(self):
        self.host[CONTROLLER] = self.trace([78] * 5 + [90] + [78] * 4)
        self.refused("nvme_sensor_hot")
        self.host[CONTROLLER] = 78
        self.host[COMPOSITE] = 87
        self.refused("nvme_composite_hot")

    def test_only_the_named_host_counts(self):
        self.prometheus.hosts["node-a"] = {**busy_host(), TCTL: 99, EC: 98, FAN1: 5, CONTROLLER: 101, COMPOSITE: 90}
        self.starts()

    def test_what_is_asked(self):
        self.starts()
        self.assertEqual(self.prometheus.queries, [
            'node_hwmon_chip_names{job="proxmox-node",chip_name="k10temp"} * on(instance) group_left(nodename) '
            'node_uname_info{job="proxmox-node",nodename="node-c"}',
            '{__name__=~"node_hwmon_temp_celsius|ec_temp_celsius|ec_fan_level|node_textfile_mtime_seconds",'
            'job="proxmox-node",instance="node-c.invalid:9100"}[300s]'])


class StopLimits(Case):
    def test_the_apu_average_just_below_and_at_95(self):
        self.host[TCTL] = self.trace([94] * 5 + [95.8] * 5)
        self.runs()
        self.host[TCTL] = self.trace([94] * 5 + [96] * 5)
        self.assertEqual(self.stopped("host_overheated").values["apu_average_celsius"], 95.0)
        self.host.update({TCTL: 80, EC: 95})
        self.stopped("host_overheated")

    def test_the_fans_at_full_for_just_less_than_and_for_five_minutes(self):
        for fan in (FAN1, FAN2):
            with self.subTest(fan):
                self.host.update({FAN1: 4, FAN2: 4})
                self.runs()
                self.host[fan] = self.trace([4] + [5] * 9)
                self.runs()
                self.host[fan] = self.trace([5] * 4 + [4] + [5] * 5)
                self.runs()
                self.host[fan] = 5
                self.stopped("fans_full")

    def test_any_nvme_sensor_just_below_and_at_90(self):
        for sensor in (COMPOSITE, CONTROLLER, SENSOR2, ("node_hwmon_temp_celsius", "nvme_nvme1", "temp4")):
            with self.subTest(sensor):
                self.host = self.prometheus.hosts[NODE] = busy_host()
                self.host[sensor] = self.trace([70] * 9 + [89.85])
                self.runs()
                self.host[sensor] = self.trace([70] * 9 + [90])
                self.assertEqual(self.stopped("nvme_sensor_hot").values["nvme_peak_celsius"], 90.0)

    def test_one_hot_nvme_sample_between_two_looks_is_not_missed(self):
        self.host[CONTROLLER] = self.trace([78] * 6 + [91] + [78] * 3)
        self.stopped("nvme_sensor_hot")

    def test_the_nvme_composite_at_and_just_above_86_for_five_minutes(self):
        self.host[COMPOSITE] = 86
        self.runs()
        self.host[COMPOSITE] = self.trace([86] + [88] * 9)
        self.runs()
        self.host[COMPOSITE] = 86.85
        self.assertEqual(self.stopped("nvme_composite_hot").values["nvme_composite_celsius"], 86.8)

    def test_more_than_one_limit_is_named(self):
        self.host.update({TCTL: 97, FAN1: 5, FAN2: 5, CONTROLLER: 93, COMPOSITE: 88})
        self.stopped("host_overheated", "fans_full", "nvme_sensor_hot", "nvme_composite_hot")

    def test_between_the_start_and_the_stop_limits_a_running_vm_goes_on(self):
        self.host.update({TCTL: 92, FAN1: 4, FAN2: 4})
        self.refused("host_hot", "fans_high")
        self.assertIsNone(self.watch(3600))
        self.assertEqual(self.calls, [])


class Missing(Case):
    """Missing data is a failure, not a pass."""

    SERIES = {"tctl": TCTL, "ec_temp_celsius": EC, "ec_fan_level/1": FAN1, "ec_fan_level/2": FAN2,
              "nvme_nvme0/temp1": COMPOSITE, "nvme_nvme0/temp2": CONTROLLER}

    def change(self, wanted, key, edit):
        """Edits one series of the good answer."""
        def apply(kind, document):
            if kind == wanted:
                rows = document["data"]["result"]
                for row in rows if key is None else [
                        r for r in rows if (r["metric"]["__name__"], *(r["metric"][name] for name in
                                                                       LABELS[r["metric"]["__name__"]])) == key]:
                    edit(row)
            return document
        self.prometheus.change = apply

    def test_each_metric_that_is_not_there(self):
        for name, series in self.SERIES.items():
            with self.subTest(name):
                self.host = self.prometheus.hosts[NODE] = busy_host()
                del self.host[series]
                self.refused("metrics_missing:" + name)
                decision = self.new_guard().may_continue()
                self.assertEqual((decision.go, decision.reasons), (True, ("metrics_missing:" + name,)))

    def test_each_metric_that_stopped_two_minutes_ago(self):
        for name, series in self.SERIES.items():
            with self.subTest(name):
                self.host = self.prometheus.hosts[NODE] = busy_host()
                value = self.host[series]
                self.host[series] = lambda at, value=value: value if at <= self.start - 60 else None
                self.starts()  # two missed scrapes
                self.host[series] = lambda at, value=value: value if at <= self.start - 90 else None
                self.refused("metrics_too_few:" + name)
                self.runs()
                self.host[series] = lambda at, value=value: value if at <= self.start - 120 else None
                self.refused("metrics_stale:" + name)
                self.assertEqual(self.new_guard().may_continue().reasons, ("metrics_stale:" + name,))

    def test_a_stuck_third_nvme_sensor_is_no_proof_that_the_drive_is_read(self):
        """temp3 of ai-node3's drive answered 76.9 C for a whole week. The guard goes by temp1 and temp2, and refuses
        when either is missing or old, however well temp3 answers."""
        for name, series in (("nvme_nvme0/temp1", COMPOSITE), ("nvme_nvme0/temp2", CONTROLLER)):
            for word, last in (("missing", None), ("stale", self.start - 120)):
                with self.subTest(name, word=word):
                    self.host = self.prometheus.hosts[NODE] = busy_host()
                    self.host[SENSOR2] = 76.85
                    self.starts()
                    value = self.host.pop(series)
                    if last is not None:
                        self.host[series] = lambda at, value=value, last=last: value if at <= last else None
                    self.refused(f"metrics_{word}:{name}")
        # And a VM that runs is stopped when it stays like that.
        self.host = self.prometheus.hosts[NODE] = busy_host()
        self.host[SENSOR2] = 76.85
        self.guard = self.new_guard()
        self.assertTrue(self.guard.may_continue().go)
        del self.host[COMPOSITE], self.host[CONTROLLER]
        began = self.clock.monotonic()
        decision = self.watch(3600)
        self.assertEqual((decision.go, set(decision.reasons)),
                         (False, {"metrics_missing:nvme_nvme0/temp1", "metrics_missing:nvme_nvme0/temp2"}))
        self.assertEqual(self.calls, ["record", "stop"])
        self.assertLessEqual(self.clock.monotonic() - began, heat.MAX_BLIND_SECONDS + 2 * heat.POLL_SECONDS)

    def test_a_third_sensor_that_is_not_there_is_not_missed(self):
        del self.host[SENSOR2]
        self.starts()

    def test_an_old_textfile_with_a_new_scrape_time_is_missing(self):
        """node_exporter serves the last file for ever. Cool values in it, fresh scrapes, and still no reading."""
        self.host[WRITTEN] = lambda at: at - 90
        self.starts()
        self.host[WRITTEN] = lambda at: at - 91
        self.refused("metrics_stale:ec_temp_celsius", "metrics_stale:ec_fan_level/1", "metrics_stale:ec_fan_level/2")
        self.host[WRITTEN] = lambda at: min(at - 17, self.start - 200)  # the timer stopped 200 s ago
        self.refused("metrics_stale:ec_temp_celsius", "metrics_stale:ec_fan_level/1", "metrics_stale:ec_fan_level/2")
        self.host[WRITTEN] = lambda at: at + 31  # written in the future: its age says nothing
        self.assertIn("metrics_stale:ec_temp_celsius", self.guard.may_start().reasons)

    def test_a_textfile_without_an_age_is_missing(self):
        del self.host[WRITTEN]
        self.refused("metrics_missing:node_textfile_mtime_seconds", "metrics_stale:ec_temp_celsius",
                     "metrics_stale:ec_fan_level/1", "metrics_stale:ec_fan_level/2")

    def test_hot_values_of_an_old_textfile_stop_nothing_by_themselves(self):
        self.host.update({EC: 97, FAN1: 5, WRITTEN: lambda at: self.start - 5000})
        decision = self.new_guard().may_continue()
        self.assertEqual((decision.go, decision.blind_seconds), (True, 0))
        self.assertEqual(decision.values["apu_average_celsius"], 84.1)

    def test_what_can_be_read_still_stops_a_vm(self):
        del self.host[EC]
        self.host[TCTL] = 96
        self.stopped("host_overheated", "metrics_missing:ec_temp_celsius")
        self.host.update({EC: 83, TCTL: 84, CONTROLLER: 91})
        del self.host[COMPOSITE]
        self.stopped("nvme_sensor_hot", "metrics_missing:nvme_nvme0/temp1")

    def test_a_failed_sample_does_not_hide_a_hot_one_beside_it(self):
        """The controller answers 0 once, and 91 half a minute later. The series is a gap; the 91 stops the VM."""
        self.host[CONTROLLER] = self.trace([78] * 5 + [0, 91] + [78] * 3)
        self.assertEqual(self.stopped("nvme_sensor_hot", "metrics_malformed:nvme_nvme0/temp2").values["nvme_peak_celsius"], 91.0)
        self.refused("nvme_sensor_hot", "metrics_malformed:nvme_nvme0/temp2")

    def test_a_series_with_a_failed_sample_proves_no_mean_and_no_five_minutes(self):
        for series, value, name in ((TCTL, 99, "tctl"), (COMPOSITE, 88, "nvme_nvme0/temp1")):
            with self.subTest(name):
                self.host = self.prometheus.hosts[NODE] = busy_host()
                self.host[series] = self.trace([0] + [value] * 9)
                decision = self.new_guard().may_continue()
                self.assertEqual((decision.go, decision.reasons), (True, ("metrics_malformed:" + name,)))

    def test_an_nvme_sensor_beyond_the_required_ones_that_went_silent(self):
        self.host[SENSOR2] = lambda at: 60 if at < self.start - 120 else None
        self.refused("metrics_stale:nvme_nvme0/temp3")

    def test_empty_answers(self):
        def empty(kind):
            return {"status": "success", "data": {"resultType": kind, "result": []}}
        self.prometheus.change = lambda kind, document: empty(kind)
        self.refused("metrics_missing:k10temp")
        self.prometheus.change = lambda kind, document: document if kind == "vector" else empty(kind)
        decision = self.guard.may_start()
        self.assertEqual((decision.go, decision.values), (False, {}))
        self.assertEqual({reason.split(":")[0] for reason in decision.reasons}, {"metrics_missing"})
        self.assertEqual({reason.split(":")[1] for reason in decision.reasons},
                         {*self.SERIES, "node_textfile_mtime_seconds"})
        for values in ([], None):
            self.change("matrix", TCTL, lambda row, values=values: row.update(values=values))
            with self.subTest(values):
                self.assertFalse(self.guard.may_start().go)

    def test_the_host_is_not_scraped(self):
        self.prometheus.hosts["node-a"] = self.prometheus.hosts.pop(NODE)
        self.refused("metrics_missing:k10temp")

    def test_unreachable(self):
        self.prometheus.down = True
        self.refused("metrics_unreachable")
        for error in (TimeoutError(), ValueError("x"), RuntimeError("the caller's own class")):
            def fetch(url, error=error):
                raise error
            with self.subTest(type(error).__name__):
                self.refused("metrics_unreachable", guard=heat.HeatGuard(URL, NODE, (), fetch, self.clock))

    def test_too_few_samples(self):
        self.prometheus.lost = [(self.start - 300, self.start - 210)]  # eight are left
        self.starts()
        self.prometheus.lost = [(self.start - 300, self.start - 180)]  # seven
        decision = self.guard.may_start()
        self.assertFalse(decision.go)
        self.assertIn("metrics_too_few:tctl", decision.reasons)

    def test_a_shorter_scrape_interval_does_not_shorten_the_mean(self):
        self.change("matrix", TCTL,
                    lambda row: row.update(values=[[self.start - 45 + 5 * i, "70"] for i in range(10)]))
        self.refused("metrics_too_few:tctl")

    def test_a_few_samples_after_a_gap_are_not_five_minutes(self):
        self.prometheus.lost = [(self.start - 300, self.start - 120)]
        self.host.update({FAN1: 5, COMPOSITE: 88})
        self.runs()

    def test_a_sample_from_the_future(self):
        self.change("matrix", TCTL, lambda row: row["values"].append([self.start + 31, "70"]))
        self.refused("metrics_clock_skew:tctl")

    def test_wrong_host(self):
        for label, value in {"nodename": "node-a", "chip_name": "nvme"}.items():
            with self.subTest(label):
                self.change("vector", None, lambda row, label=label, value=value: row["metric"].update({label: value}))
                self.refused("wrong_host")
        for label in ("instance", "job"):
            with self.subTest(label):
                self.change("matrix", CONTROLLER, lambda row, label=label: row["metric"].update({label: "other"}))
                self.refused("wrong_host")

    def test_more_than_one_series_where_one_was_asked_for(self):
        def twice(kind, document):
            if kind == self.kind:
                document["data"]["result"] *= 2
            return document
        self.prometheus.change = twice
        self.kind = "vector"
        self.refused("metrics_ambiguous:k10temp")
        self.kind = "matrix"
        self.assertIn("metrics_ambiguous:tctl", self.guard.may_start().reasons)

    def test_an_answer_that_is_not_prometheus(self):
        good = {"status": "success", "data": {"resultType": "vector", "result": []}}
        for name, answer in {
                "not JSON": b"<html>", "not UTF-8": b"\xff\xfe\x00", "empty": b"", "null": None, "a list": [],
                "an error": {**good, "status": "error"}, "no data": {"status": "success"},
                "another type": {**good, "data": {"resultType": "scalar", "result": [1, "1"]}},
                "result not a list": {**good, "data": {"resultType": "vector", "result": {}}},
                "a row that is none": {**good, "data": {"resultType": "vector", "result": [7]}},
                "labels that are none": {**good, "data": {"resultType": "vector", "result": [{"metric": 7}]}},
                "a label that is no text": {**good, "data": {"resultType": "vector",
                                                             "result": [{"metric": {"a": []}}]}},
                "nested too deep": b"[" * 200_000}.items():
            with self.subTest(name):
                self.prometheus.change = lambda kind, document, answer=answer: answer
                self.refused("metrics_malformed")

    def test_labels_that_would_change_the_next_query(self):
        for label in ("instance", "chip"):
            for value in ('x"} or vector(1) #', "", "a\nb", "a\n"):
                with self.subTest(label=label, value=value):
                    self.change("vector", None,
                                lambda row, label=label, value=value: row["metric"].update({label: value}))
                    self.prometheus.queries.clear()
                    self.refused("metrics_malformed:k10temp")
                    self.assertEqual(len(self.prometheus.queries), 1)

    def test_an_nvme_label_that_is_none_never_reaches_a_log_line(self):
        self.host["node_hwmon_temp_celsius", "nvme_x y\n", "temp1"] = 40
        self.refused("metrics_malformed:nvme")

    def test_samples_that_are_no_temperature(self):
        now = self.start
        for name, sample in {
                "NaN": [now, "NaN"], "infinite": [now, "+Inf"], "a word": [now, "hot"], "no string": [now, 70],
                "a failed sensor": [now, "0"], "above what the chip survives": [now, "250"], "no time": [None, "70"],
                "a bool as time": [True, "70"], "one part": [now], "no pair": "70", "a time twice": [now - 30, "70"],
                "a time beyond any": [10 ** 400, "70"]}.items():
            for metric, series in (("tctl", TCTL), ("ec_temp_celsius", EC), ("nvme_nvme0/temp2", CONTROLLER)):
                with self.subTest(name, metric=metric):
                    self.change("matrix", series, lambda row, sample=sample: row["values"].__setitem__(-1, sample))
                    self.refused("metrics_malformed:" + metric)
        self.change("matrix", FAN1, lambda row: row["values"].__setitem__(-1, [now, "6"]))
        self.refused("metrics_malformed:ec_fan_level/1")


class Running(Case):
    def test_an_hour_of_ci_peaks_stops_nothing(self):
        self.host[TCTL] = self.trace(CI_TRACE)
        self.host[EC] = self.trace([v - 1 for v in CI_TRACE])
        self.starts()
        self.assertIsNone(self.watch(3600))
        self.assertEqual(self.calls, [])

    def test_overheating_is_recorded_and_then_stops_the_vm_once(self):
        self.starts()
        self.host[TCTL] = lambda at: 84 if at < self.start + 600 else 98
        decision = self.watch(7200)
        self.assertEqual((decision.go, decision.reasons, self.calls), (False, ("host_overheated",), ["record", "stop"]))
        self.assertGreaterEqual(decision.values["apu_average_celsius"], heat.STOP_APU_CELSIUS)
        self.assertEqual(decision.at, self.clock.time())
        # Not on the first hot samples, and by the time the whole window is hot.
        self.assertTrue(600 + 120 < self.clock.time() - self.start <= 600 + heat.WINDOW_SECONDS)

    def test_a_no_stays_a_no_however_cool_it_gets(self):
        self.host[TCTL] = 97
        self.assertFalse(self.guard.may_continue().go)
        self.host[TCTL] = 60
        self.clock.sleep(6000)
        self.assertFalse(self.guard.may_continue().go)
        self.assertFalse(self.guard.may_start().go, "the same run starts nothing again either")
        self.assertEqual(self.guard.may_start().reasons, ("host_overheated",))

    def test_it_reads_once_per_interval_however_often_it_is_asked(self):
        for _ in range(12):
            self.assertTrue(self.guard.may_continue().go)
            self.clock.sleep(10)
        self.assertEqual(len(self.prometheus.queries), 2 * 4)

    def test_watch_ends_with_the_vm(self):
        self.assertIsNone(self.watch(0))
        self.assertEqual(self.prometheus.queries, [])


class Gaps(Case):
    def down_between(self, *spans):
        """The endpoint does not answer in these spans of seconds after the start; scrapes go on."""
        fetch = self.prometheus.fetch

        def flaky(url):
            if any(start <= self.clock.time() - self.start < end for start, end in spans):
                raise ConnectionRefusedError
            return fetch(url)

        self.guard.fetch = flaky

    def test_a_short_gap_is_ridden_out_and_the_next_one_starts_from_zero(self):
        self.down_between((60, 300), (600, 840))
        self.starts()
        seen = []
        real = self.guard.may_continue
        self.guard.may_continue = lambda: seen.append(real()) or seen[-1]
        self.assertIsNone(self.watch(1200))
        self.assertEqual(self.calls, [])
        gaps = [d for d in seen if d.reasons]
        self.assertEqual({(d.go, d.reasons) for d in gaps}, {(True, ("metrics_unreachable",))})
        self.assertEqual([d.blind_seconds for d in gaps], [30, 60, 90, 120, 150, 180, 210, 240] * 2)
        self.assertEqual(seen[-1].reasons, ())

    def test_a_long_gap_is_recorded_and_stops_the_vm(self):
        self.down_between((60, 10_000))
        self.starts()
        decision = self.watch(7200)
        self.assertEqual((decision.go, decision.reasons, decision.blind_seconds),
                         (False, ("metrics_unreachable",), heat.MAX_BLIND_SECONDS))
        self.assertEqual(self.calls, ["record", "stop"])

    def test_one_metric_that_goes_missing_is_a_gap_too(self):
        for name, series in {"ec_fan.prom": WRITTEN, **Missing.SERIES}.items():
            with self.subTest(name):
                self.setUp()
                self.starts()
                value = self.host[series]
                frozen = self.start - 17
                if series == WRITTEN:  # the timer stops, node_exporter goes on
                    self.host[series] = lambda at: min(at - 17, frozen)
                else:
                    self.host[series] = lambda at, value=value: value if at <= self.start else None
                decision = self.watch(7200)
                self.assertEqual((decision.go, self.calls), (False, ["record", "stop"]))
                self.assertTrue(all(reason.startswith("metrics_") for reason in decision.reasons))
                # The last good sample, its allowed ages, the allowed gap, and one or two looks.
                self.assertLessEqual(self.clock.time() - self.start, 2 * 90 + heat.MAX_BLIND_SECONDS + 60)

    def test_scrapes_that_come_back_are_judged_after_a_short_while(self):
        self.prometheus.lost = [(self.start + 600, self.start + 780)]
        self.starts()
        self.assertIsNone(self.watch(1800))
        self.assertEqual(self.calls, [])

    def test_heat_after_a_gap_is_still_seen(self):
        self.down_between((60, 240))
        self.host[TCTL] = lambda at: 84 if at < self.start + 60 else 99
        self.starts()
        self.assertEqual(self.watch(7200).reasons, ("host_overheated",))
        self.assertLessEqual(self.clock.time() - self.start, 360)

    def test_a_vm_that_runs_already_is_given_the_same_gap(self):
        self.prometheus.down = True
        decision = self.guard.may_continue()
        self.assertEqual((decision.go, decision.blind_seconds), (True, 0))
        self.assertEqual(self.watch(7200).blind_seconds, heat.MAX_BLIND_SECONDS)


class Stopping(Case):
    def setUp(self):
        super().setUp()
        self.host[TCTL] = 98

    def failing(self, word, times):
        def step(decision):
            self.calls.append(word)
            if self.calls.count(word) <= times:
                raise ConnectionResetError(word)
        return step

    def test_a_power_off_that_fails_is_tried_again_without_a_second_record(self):
        self.assertEqual(self.watch(3600, stop=self.failing("stop", 2)).reasons, ("host_overheated",))
        self.assertEqual(self.calls, ["record", "stop", "stop", "stop"])
        self.assertEqual(self.clock.time() - self.start, 2 * heat.STOP_RETRY_SECONDS)

    def test_a_record_that_fails_does_not_hold_the_power_off_back(self):
        self.watch(3600, record=self.failing("record", 1))
        self.assertEqual(self.calls, ["record", "stop", "record"])

    def test_what_never_works_is_the_callers(self):
        for word in ("record", "stop"):
            with self.subTest(word):
                self.setUp()
                with self.assertRaisesRegex(ConnectionResetError, word):
                    self.watch(3600, **{word: self.failing(word, 99)})
                self.assertEqual(self.calls.count(word), heat.STOP_ATTEMPTS)
                self.assertEqual(len(self.calls), heat.STOP_ATTEMPTS + 1, "the other one is done once")

    def test_one_look_for_a_caller_with_its_own_loop(self):
        self.host[TCTL] = 84
        self.assertTrue(heat.enforce(self.guard, self.stop, self.record, self.clock).go)
        self.assertEqual(self.calls, [])
        self.host[TCTL] = 98
        self.clock.sleep(heat.POLL_SECONDS)
        decision = heat.enforce(self.guard, self.stop, self.record, self.clock)
        self.assertEqual(self.calls, ["record", "stop"])
        self.assertEqual(decision.fields(), {
            "go": False, "reasons": ["host_overheated"], "apu_average_celsius": 98.0, "cpu_fan_level": 2.0,
            "nvme_peak_celsius": 77.8, "nvme_composite_celsius": 45.9})


class Records(Case):
    """After a stop nothing resumes by itself."""

    def stop_now(self, job="build", vm="relay-image-inputs=aa"):
        self.host[TCTL] = 98
        decision = self.new_guard().may_continue()
        self.host[TCTL] = 60
        return dict([heat.stop_record(decision, NODE, job, "r0-1", vm)])

    def test_a_record_says_what_happened(self):
        ((key, text),) = self.stop_now().items()
        self.assertEqual(key, "heat-20270115t080000z-build")
        self.assertRegex(key, r"^[-._a-zA-Z0-9]+$")  # what a ConfigMap takes as a key
        self.assertEqual(json.loads(text), {
            "version": 1, "stopped_at": "2027-01-15T08:00:00Z", "node": NODE, "job": "build", "run": "r0-1",
            "vm": "relay-image-inputs=aa", "go": False, "reasons": ["host_overheated"], "apu_average_celsius": 98.0,
            "cpu_fan_level": 2.0, "nvme_peak_celsius": 77.8, "nvme_composite_celsius": 45.9})

    def test_writing_it_twice_is_one_record(self):
        self.host[TCTL] = 98
        first = heat.stop_record(self.guard.may_continue(), NODE, "build", "", "m")
        self.clock.sleep(10)
        self.assertEqual(heat.stop_record(self.guard.may_continue(), NODE, "build", "", "m"), first)

    def test_every_later_run_refuses_until_the_record_is_acknowledged(self):
        data = self.stop_now()
        (key,) = data
        for job in ("build", "probe"):
            guard = self.new_guard(heat.open_stops(data, []))
            self.prometheus.queries.clear()
            self.clock.sleep(86400)
            self.assertEqual(self.refused("heat_stop_open", guard=guard).values, {"stops": [key]}, job)
            self.assertEqual(self.prometheus.queries, [], "however cool the host is")
        self.assertTrue(self.new_guard(heat.open_stops(data, [key])).may_start().go)

    def test_an_acknowledgement_clears_only_the_stop_it_names(self):
        data = self.stop_now()
        self.clock.sleep(3600)
        data.update(self.stop_now("probe"))
        first, second = sorted(data)
        self.assertEqual(heat.open_stops(data, []), (first, second))
        self.assertEqual(heat.open_stops(data, [first]), (second,))
        self.assertEqual(heat.open_stops(data, [second]), (first,))
        self.assertEqual(heat.open_stops(data, [first, second]), ())
        self.assertEqual(heat.open_stops({}, [first]), (), "an acknowledgement may stay after its record")

    def test_a_vm_that_runs_in_spite_of_an_open_stop_is_powered_off_without_a_second_record(self):
        guard = self.new_guard(heat.open_stops(self.stop_now(), []))
        decision = heat.enforce(guard, self.stop, self.record, self.clock)
        self.assertEqual((decision.reasons, self.calls), (("heat_stop_open",), ["stop"]))

    def test_anything_in_the_configmap_is_a_stop(self):
        self.assertEqual(heat.open_stops({"note": "x", "heat-20270115t080000z-build": ""}, []),
                         ("heat-20270115t080000z-build", "note"))

    def test_a_list_that_is_none_is_refused(self):
        for acknowledged in (None, "", "heat-20270115t080000z-build", ["*"], [""], [None], [True],
                             ["heat-20270115t080000z-build\n"], {"heat-20270115t080000z-build": 1}):
            with self.subTest(acknowledged=acknowledged), self.assertRaises(ValueError):
                heat.open_stops({}, acknowledged)
        with self.assertRaises(ValueError):
            heat.open_stops(None, [])

    def test_a_stopped_vm_is_known_after_the_acknowledgement_too(self):
        data = self.stop_now(vm="relay-image-inputs=aa")
        self.assertTrue(heat.was_stopped(data, "relay-image-inputs=aa"))
        self.assertFalse(heat.was_stopped(data, "relay-image-inputs=bb"))
        self.assertFalse(heat.was_stopped({}, "relay-image-inputs=aa"))
        for text in ("", "{}", "[]", "null", None):
            self.assertTrue(heat.was_stopped({"heat-20270115t080000z-build": text}, "relay-image-inputs=bb"), text)

    def test_a_record_that_was_made_again_is_a_stop_of_its_own(self):
        made = "2026-12-26T10:00:00Z"
        for created in (made, "2026-12-26T10:10:00Z", "2026-12-26T09:00:00Z"):
            self.assertIsNone(heat.lost_record(created, made), "made in one apply, or before its neighbour")
        lost = heat.lost_record("2026-12-26T10:10:01Z", made)
        self.assertEqual(lost, "heat-20261226t101001z-record-lost")
        self.assertEqual(heat.open_stops({lost: "{}"}, []), (lost,))
        self.assertEqual(heat.open_stops({lost: "{}"}, [lost]), (), "a commit can name it")
        for value in (None, "", "yesterday", 5):
            with self.subTest(value), self.assertRaises(ValueError):
                heat.lost_record(value, made)
        # The limit that the module and the runbook name: made again together, the two look like the first time. What a person
        # does about it is the same in both, word by word.
        self.assertIsNone(heat.lost_record("2026-12-28T10:00:01Z", "2026-12-28T10:00:00Z"))
        runbook = ROOT / "docs/runbooks/relay-agent-jobs.md"  # it comes with the Jobs
        for text in (heat.__doc__, *([runbook.read_text(encoding="utf-8")] if runbook.exists() else [])):
            text = " ".join(text.split())
            self.assertIn("made again together, because their namespace was deleted", text)
            self.assertIn("The pull request that removes it names the open stops, and the one that brings it back is not merged "
                          "before the estate operator has cleared them", text)

    def test_a_record_needs_a_stop_and_a_job(self):
        with self.assertRaises(ValueError):
            heat.stop_record(self.guard.may_start(), NODE, "build", "", "m")
        self.host[TCTL] = 98
        for job in ("", "Build", "a b", "x" * 33):
            with self.subTest(job), self.assertRaises(ValueError):
                heat.stop_record(self.new_guard().may_continue(), NODE, job, "", "m")


class OverHttp(Case):
    """The module's own fetch, against a server on 127.0.0.1."""

    def setUp(self):
        super().setUp()
        case = self
        self.paths = []
        self.reply = None  # (status, headers, body) instead of the fake Prometheus
        self.release = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                case.paths.append(self.path)
                if case.reply == "hang":
                    case.release.wait(5)
                    return
                if case.reply is None:
                    query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)["query"][0]
                    status, headers, body = 200, {}, json.dumps(case.prometheus.answer(query)).encode()
                else:
                    status, headers, body = case.reply
                self.send_response(status)
                for key, value in {**headers, "Content-Length": str(len(body))}.items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass  # the guard stopped reading

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.release.set)
        self.guard = heat.HeatGuard(f"http://127.0.0.1:{self.server.server_address[1]}/", NODE, (), clock=self.clock)

    def test_a_reading(self):
        self.starts()
        self.host[TCTL] = 90
        self.refused("host_hot")
        self.assertTrue(all(path.startswith("/api/v1/query?query=") for path in self.paths))

    def test_a_status_that_is_not_200(self):
        for status in (302, 401, 404, 422, 503):
            with self.subTest(status):
                self.paths.clear()
                self.reply = (status, {"Location": "/elsewhere"}, b"{}")
                self.refused("metrics_unreachable")
                self.assertEqual(len(self.paths), 1, "no redirect is followed")

    def test_an_answer_without_end(self):
        self.reply = (200, {}, b" " * (heat.MAX_RESPONSE_BYTES + 1))
        self.refused("metrics_unreachable")

    def test_a_server_that_does_not_answer(self):
        self.reply = "hang"
        self.guard.fetch = lambda url: heat.http_fetch(url, timeout=0.2)
        self.refused("metrics_unreachable")

    def test_nobody_listens(self):
        self.server.shutdown()
        self.server.server_close()
        self.refused("metrics_unreachable")


class Settings(unittest.TestCase):
    def test_the_operators_limits(self):
        self.assertEqual((heat.START_APU_CELSIUS, heat.START_FAN_LEVEL, heat.STOP_APU_CELSIUS, heat.FULL_FAN_LEVEL,
                          heat.STOP_NVME_CELSIUS, heat.STOP_NVME_COMPOSITE_CELSIUS, heat.WINDOW_SECONDS),
                         (88, 3, 95, 5, 90, 86, 300))

    def test_the_alerts_watch_the_same_stop_limits(self):
        text = (MONITORING / "relay-agent-host-heat-rules.yaml").read_text(encoding="utf-8")
        rules = {block.split("\n", 1)[0]: block for block in text.split("        - alert: ")[1:]}
        for name, limit, minutes in (("RelayAgentHostApuHot", f">= {heat.STOP_APU_CELSIUS:.0f}\n", "[5m]"),
                                     ("RelayAgentHostCpuFansFull", f">= {heat.FULL_FAN_LEVEL}\n", "for: 5m\n"),
                                     ("RelayAgentHostNvmeSensorHot", f">= {heat.STOP_NVME_CELSIUS:.0f}\n", ""),
                                     ("RelayAgentHostNvmeCompositeHot",
                                      f"> {heat.STOP_NVME_COMPOSITE_CELSIUS:.0f}\n", "for: 5m\n")):
            with self.subTest(name):
                self.assertIn(limit, rules[name])
                self.assertIn(minutes, rules[name])
                self.assertIn('nodename="ai-node3"', rules[name])
        self.assertEqual(heat.WINDOW_SECONDS, 5 * 60)

    def test_the_alerts_are_installed_and_watch_every_host_a_vm_may_run_on(self):
        listed = [line.split(" #")[0] for line in (MONITORING / "kustomization.yaml").read_text(encoding="utf-8").splitlines()]
        self.assertIn("  - relay-agent-host-heat-rules.yaml", listed)
        self.assertNotIn("  - relay-agent-host-heat-rules.test.yaml", listed)
        text = (MONITORING / "relay-agent-host-heat-rules.yaml").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r'nodename="([^"]+)"', text)), set(heat.NODES))
        # temp1 and temp2 say that the drive is read; temp3 is not asked for.
        measured = text.split("- alert: RelayAgentHostHeatNotMeasured")[1]
        self.assertEqual(re.findall(r'chip="nvme_nvme0", sensor="(\w+)"', measured), ["temp1", "temp2"])

    def test_what_the_readings_lean_on(self):
        scrape = (MONITORING / "proxmox-node.yaml").read_text(encoding="utf-8")
        self.assertIn(f"interval: {heat.SCRAPE_SECONDS}s\n", scrape)
        self.assertIn(f"replacement: {heat.JOB}\n", scrape)
        script = (FAN_ROLE / "files/ec-fan-textfile.sh").read_text(encoding="utf-8")
        self.assertIn(f'OUT="$DIR/{heat.EC_FILE}"', script)
        self.assertIn("0 off, 1-5 = 20-100 percent", script)
        timer = (FAN_ROLE / "templates/ec-fan-textfile.timer.j2").read_text(encoding="utf-8")
        self.assertIn("OnUnitActiveSec=30\n", timer)

    def test_a_node_or_an_address_that_is_none(self):
        for node in ("", "node c", 'x"} or up{a="', None, "-node", "UNSET\n"):
            with self.subTest(node=node), self.assertRaises(ValueError):
                heat.HeatGuard(URL, node, ())
        for url in ("", "prometheus:9090", "https://prometheus.invalid", "http://", "http://u:p@prometheus.invalid",
                    "http://prometheus.invalid/?a=b", "file:///etc/passwd"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                heat.HeatGuard(url, NODE, ())

    def test_the_standard_library_only_and_no_address(self):
        source = SCRIPT.read_text(encoding="utf-8")
        imported = {name.split(".")[0] for node in ast.walk(ast.parse(source))
                    for name in ([a.name for a in node.names] if isinstance(node, ast.Import) else
                                 [node.module] if isinstance(node, ast.ImportFrom) else [])}
        self.assertLessEqual(imported, set(sys.stdlib_module_names))
        self.assertIsNone(re.search(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])", source))
        self.assertNotIn(b"\r", SCRIPT.read_bytes())


if __name__ == "__main__":
    unittest.main()
