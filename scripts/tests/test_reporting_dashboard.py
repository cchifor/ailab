"""The AI Lab Fleet dashboard (scripts/gen-reporting-dashboard.py) and its generated ConfigMap.

The review bots skip reporting-dashboard.yaml (pr_reviewer_exclude_globs: it is one ~170 KB JSON line), so
nothing checked that the committed file is what the generator writes (reviewer-codex on #1891). Pinned here:

  * the committed ConfigMap is byte for byte what the generator writes now (run in a scratch copy of the
    tree: the generator writes its output next to itself when imported, and it reads the Local Drives
    generator beside it), and a run writes nothing else (loading the Local Drives generator does not write
    that dashboard's ConfigMap);
  * the Hypervisors row's two drive views (owner, 2026-11-20), which replaced #1891's four NVMe tiles, which
    had replaced two mixed-unit NVMe panels: all of those are gone; the two views sit side by side in the
    16x10 block the tiles filled, half each, and nothing repeats; the latency view is one ms line per host
    (reads and writes together), no fill, legend `nvme0n1 @ <host>`; the usage view is ONE panel drawing each
    host's pool used bytes and one dashed red capacity line (the max over the hosts), with the consumers as
    `<host> · <consumer>` 1 px lines, also rows of a Name-sorted legend table of last values, and the host
    totals as 2 px lines in pinned colours; its guests are named by the Local Drives generator's own query, not a
    copy (which reads $host: a hidden, always-All `host` variable); the drive line is 8 high, as the lines above;
  * the Hypervisors row's line above the drive panels (owner, 2026-11-20; chosen by the USE method in a Codex
    cross-review): Root Disk Used % and CPU Governor per Hypervisor are gone; Disk Throughput per Hypervisor
    (read+ / write-, NVMe whole drives) is at x=0 and Pressure Stall per Hypervisor (CPU / memory / I/O "some")
    at x=16, each with exactly its queries, unit and axis, one colour per host and the line style per series;
    no second CPU or memory panel, and none of the panels considered before (PSI pair, NVMe endurance);
  * both views link to the Local Drives dashboard (uid ailab-local-drives) with the time range; the dashboard
    header links there too.

What the queries RETURN is checked with promtool in test_reporting_dashboard_promql.py.

    python3 -m unittest discover -s scripts/tests -p "test_reporting_dashboard.py" -v
"""
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GEN = ROOT / "scripts/gen-reporting-dashboard.py"
LD_GEN = ROOT / "scripts/gen-local-drives-dashboard.py"
OUT_REL = Path("kubernetes/apps/infrastructure/monitoring/reporting-dashboard.yaml")
COMMITTED = ROOT / OUT_REL


def _dashboard(text):
    return json.loads(json.loads(text)["data"]["reporting.json"])


def _local_drives():
    spec = importlib.util.spec_from_file_location("gen_local_drives_dashboard", LD_GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DASH = _dashboard(COMMITTED.read_text(encoding="utf-8"))
LATENCY = "Disk Latency per Hypervisor (NVMe, average per I/O)"
USAGE = "Disk Usage by Consumer (local-lvm thin pool)"
GONE = ("NVMe Writes per Day", "NVMe Wear (", "NVMe Life Used", "NVMe Written · last 24 h",
        "NVMe Days to 100% (7-day rate)", "Thin Pool Used (local-lvm)")
LOCAL_DRIVES = "/d/ailab-local-drives/?${__url_time_range}"


def _panel(title):
    return next(p for p in DASH["panels"] if p["title"] == title)


def _props(panel, name):
    """The override properties for the series `name`, as {id: value}."""
    o = next(o for o in panel["fieldConfig"]["overrides"] if o["matcher"] == {"id": "byName", "options": name})
    return {p["id"]: p["value"] for p in o["properties"]}


def _run_generator(d):
    """Run the generator in the scratch tree `d` (it writes its output next to itself), the Local Drives generator
    beside it."""
    (Path(d) / "scripts").mkdir()
    (Path(d) / OUT_REL).parent.mkdir(parents=True)
    for g in (GEN, LD_GEN):
        shutil.copy(g, Path(d) / "scripts" / g.name)
    return subprocess.run([sys.executable, str(Path(d) / "scripts" / GEN.name)], capture_output=True, text=True,
                          timeout=120)


class GeneratedFile(unittest.TestCase):
    def test_committed_configmap_is_the_generator_output(self):
        with tempfile.TemporaryDirectory() as d:
            proc = _run_generator(d)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            fresh = (Path(d) / OUT_REL).read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(COMMITTED.read_bytes().replace(b"\r\n", b"\n"), fresh,
                         "re-run python scripts/gen-reporting-dashboard.py and commit the result")

    def test_it_writes_its_own_configmap_only(self):
        # It loads the Local Drives generator for that dashboard's queries. Loading must not write the Local Drives
        # ConfigMap too (reviewer-claude on #1896); that generator writes only under `if __name__ == "__main__"`.
        with tempfile.TemporaryDirectory() as d:
            proc = _run_generator(d)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            written = {p.relative_to(d).as_posix() for p in (Path(d) / "kubernetes").rglob("*") if p.is_file()}
        self.assertEqual(written, {OUT_REL.as_posix()})


class DriveViews(unittest.TestCase):
    def test_the_old_panels_and_tiles_are_gone(self):
        titles = [p["title"] for p in DASH["panels"]]
        self.assertFalse([t for t in titles if t.startswith(GONE)])

    def test_two_views_side_by_side_where_the_tiles_were(self):
        # #1891's four 8x5 tiles filled the block right of the temperature panel; the two views take a half each, at
        # the temperature panel's height, 8 as the line above, and the next row starts right below (owner, 2026-11-20).
        temp = _panel("Temperature per Hypervisor (APU / NVMe)")["gridPos"]
        self.assertEqual((temp["x"], temp["w"], temp["h"]), (0, 8, 8))
        above = _panel("Network per Hypervisor (RX+ / TX-)")["gridPos"]
        self.assertEqual((above["h"], temp["y"]), (8, above["y"] + above["h"]))
        self.assertEqual(_panel(LATENCY)["gridPos"], {"x": 8, "y": temp["y"], "w": 8, "h": temp["h"]})
        self.assertEqual(_panel(USAGE)["gridPos"], {"x": 16, "y": temp["y"], "w": 8, "h": temp["h"]})
        below = min(p["gridPos"]["y"] for p in DASH["panels"] if p["gridPos"]["y"] > temp["y"])
        self.assertEqual(below, temp["y"] + temp["h"])
        self.assertEqual(next(p for p in DASH["panels"] if p["gridPos"]["y"] == below)["type"], "row")

    def test_one_usage_panel_and_nothing_repeats(self):
        self.assertEqual(len([p for p in DASH["panels"] if p["title"].startswith("Disk Usage")]), 1)
        self.assertEqual([p["title"] for p in DASH["panels"] if "repeat" in p], [])

    def test_no_two_panels_overlap(self):
        boxes = [(p["title"], p["gridPos"]) for p in DASH["panels"]]
        for i, (a, ga) in enumerate(boxes):
            for b, gb in boxes[i + 1:]:
                overlap = (ga["x"] < gb["x"] + gb["w"] and gb["x"] < ga["x"] + ga["w"]
                           and ga["y"] < gb["y"] + gb["h"] and gb["y"] < ga["y"] + ga["h"])
                self.assertFalse(overlap, f"{a!r} overlaps {b!r}")

    def test_latency_is_one_ms_line_per_host_reads_and_writes_together(self):
        p = _panel(LATENCY)
        d = p["fieldConfig"]["defaults"]
        self.assertEqual(p["type"], "timeseries")
        self.assertEqual(d["unit"], "ms")
        self.assertEqual(d["custom"]["fillOpacity"], 0)
        self.assertEqual(d["custom"]["stacking"], {"mode": "none"})
        self.assertNotIn("max", d)                                   # auto range
        self.assertEqual(p["options"]["legend"], {"displayMode": "list", "placement": "bottom"})
        self.assertEqual(p["fieldConfig"]["overrides"], [])
        self.assertEqual(len(p["targets"]), 1)
        t = p["targets"][0]
        self.assertEqual(t["legendFormat"], "nvme0n1 @ {{nodename}}")
        for m in ("read_time_seconds", "write_time_seconds", "reads_completed", "writes_completed"):
            with self.subTest(m):
                self.assertIn(f'increase(node_disk_{m}_total{{job="proxmox-node",device="nvme0n1"}}[5m])', t["expr"])
        self.assertIn(") > 0)", t["expr"])                            # no 0/0 while the drive is idle
        self.assertTrue(t["expr"].startswith("max by (instance, nodename) ((1000 * ("))

    def test_usage_draws_three_host_lines_and_one_capacity_line(self):
        p = _panel(USAGE)
        d = p["fieldConfig"]["defaults"]
        self.assertEqual(p["type"], "timeseries")
        self.assertEqual(d["unit"], "bytes")                          # IEC
        self.assertEqual(d["custom"]["stacking"], {"mode": "none"})
        self.assertEqual(d["custom"]["fillOpacity"], 0)
        self.assertEqual([t["legendFormat"] for t in p["targets"]],
                         ["{{nodename}}", "capacity", "{{nodename}} · {{consumer}}"])
        used, cap, _ = (t["expr"] for t in p["targets"])
        self.assertTrue(used.startswith("max by (nodename) ("))
        self.assertIn("pve_thin_pool_data_percent{", used)
        self.assertTrue(cap.startswith("max(("))                      # one line, the max over the hosts
        self.assertIn('pve_thin_pool_size_bytes{job="proxmox-node",pool="pve/data"}', cap)
        capacity = _props(p, "capacity")
        self.assertEqual(capacity["color"], {"mode": "fixed", "fixedColor": "red"})
        self.assertEqual(capacity["custom.lineStyle"]["fill"], "dash")

    def test_consumers_are_thin_lines_and_the_host_totals_thick(self):
        # Owner, 2026-11-20: every consumer drawn (and still in the legend and the tooltip), the totals highlighted.
        p = _panel(USAGE)
        overrides = p["fieldConfig"]["overrides"]
        self.assertEqual([o for o in overrides if "custom.hideFrom" in [x["id"] for x in o["properties"]]], [])
        consumers = [o for o in overrides if o["matcher"] == {"id": "byFrameRefID", "options": "C"}]
        self.assertEqual(consumers, [{"matcher": {"id": "byFrameRefID", "options": "C"},
                                      "properties": [{"id": "custom.lineWidth", "value": 1}]}])
        # every host total is 2 px, thicker than the consumers' 1 (owner, 2026-11-20): by query (refId A, the
        # per-host used bytes), so a host added later is too
        self.assertEqual(p["targets"][0]["legendFormat"], "{{nodename}}")
        self.assertEqual([o for o in overrides if o["matcher"] == {"id": "byFrameRefID", "options": "A"}],
                         [{"matcher": {"id": "byFrameRefID", "options": "A"},
                           "properties": [{"id": "custom.lineWidth", "value": 2}]}])
        # the current hosts keep the colours they had (Grafana's classic palette, first three), pinned and distinct
        pinned = {}
        for node, color in (("ai-node1", "green"), ("ai-node2", "semi-dark-yellow"), ("ai-node3", "blue")):
            with self.subTest(node):
                self.assertEqual(_props(p, node), {"color": {"mode": "fixed", "fixedColor": color}})
                pinned[node] = color
        self.assertEqual(len(set(pinned.values())), len(pinned))
        self.assertEqual(p["fieldConfig"]["defaults"]["custom"]["fillOpacity"], 0)
        # the capacity line is as before: dashed red, 2 px
        self.assertEqual(_props(p, "capacity"), {"color": {"mode": "fixed", "fixedColor": "red"},
                                                 "custom.lineWidth": 2,
                                                 "custom.lineStyle": {"fill": "dash", "dash": [10, 10]}})

    def test_legend_is_a_name_sorted_table_of_last_values(self):
        legend = _panel(USAGE)["options"]["legend"]
        self.assertEqual(legend["displayMode"], "table")
        self.assertEqual(legend["calcs"], ["last"])
        self.assertEqual((legend["sortBy"], legend["sortDesc"]), ("Name", False))
        self.assertEqual(legend["placement"], "bottom")               # below the graph, the owner's mockup

    def test_usage_names_guests_with_the_local_drives_query(self):
        ld = _local_drives()
        e = _panel(USAGE)["targets"][2]["expr"]
        self.assertIn(ld.thin_by_guest("pve_thin_lv_allocated_bytes"), e)
        self.assertIn(ld.GUEST_NAMES, e)
        self.assertTrue(e.startswith("sum by (nodename, consumer) ("))

    def test_the_host_variable_is_hidden_and_all(self):
        # Kept for the Local Drives queries the consumer rows reuse, which read $host; nothing repeats over it.
        v = next(v for v in DASH["templating"]["list"] if v["name"] == "host")
        self.assertEqual(v["hide"], 2)
        self.assertTrue(v["includeAll"] and v["multi"])
        self.assertEqual(v["current"]["value"], ["$__all"])
        self.assertEqual(v["definition"], 'label_values(node_uname_info{job="proxmox-node"}, nodename)')
        self.assertEqual([p["title"] for p in DASH["panels"] if "$host" in json.dumps(p)], [USAGE])

    def test_both_views_link_to_local_drives_with_the_time_range(self):
        for title in (LATENCY, USAGE):
            with self.subTest(title):
                self.assertEqual([lk["url"] for lk in _panel(title)["links"]], [LOCAL_DRIVES])

    def test_the_header_links_to_local_drives(self):
        self.assertIn("/d/ailab-local-drives/", [lk["url"] for lk in DASH.get("links", [])])


THROUGHPUT = "Disk Throughput per Hypervisor (read+ / write-)"
PRESSURE = "Pressure Stall per Hypervisor (CPU / memory / I/O)"
NETWORK = "Network per Hypervisor (RX+ / TX-)"
NVME_DEVICES = 'job="proxmox-node", device=~"nvme[0-9]+n[0-9]+"'
HOST_COLOURS = [("ai-node1", "green"), ("ai-node2", "semi-dark-yellow"), ("ai-node3", "blue")]
DASHED = {"fill": "dash", "dash": [10, 10]}
DOTTED = {"fill": "dot", "dash": [0, 3]}


def _named(expr):
    """The host naming the drive panels use: the node_uname_info join of the hosts' node_exporter."""
    return (f"max by (instance, nodename) (({expr}) * on(instance) group_left(nodename) "
            'node_uname_info{job="proxmox-node"})')


def _host_colours():
    return [{"matcher": {"id": "byRegexp", "options": f"{n} .*"},
             "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]} for n, c in HOST_COLOURS]


def _style(ref, style):
    return {"matcher": {"id": "byFrameRefID", "options": ref},
            "properties": [{"id": "custom.lineStyle", "value": style}]}


class HypervisorRow(unittest.TestCase):
    def test_removed_and_never_added_panels_are_absent(self):
        titles = [p["title"] for p in DASH["panels"]]
        for t in ("Root Disk Used % per Hypervisor", "CPU Governor per Hypervisor",
                  "Host I/O & Memory Pressure (PSI)", "NVMe Endurance Used",
                  "CPU Usage per Hypervisor", "Memory Usage per Hypervisor"):
            with self.subTest(t):
                self.assertNotIn(t, titles)

    def test_one_cpu_and_one_memory_panel_per_hypervisor(self):
        # the row's CPU % and Memory % panels stay; nothing draws the same series twice (no duplicates)
        hosts_cpu = 'node_cpu_seconds_total{job="proxmox-node",mode="idle"}'
        mem = 'node_memory_MemAvailable_bytes{job="proxmox-node"}'
        for needle, title in ((hosts_cpu, "CPU % per Hypervisor"), (mem, "Memory % per Hypervisor")):
            with self.subTest(title):
                users = [p["title"] for p in DASH["panels"] if p["type"] == "timeseries"
                         and any(needle in t["expr"] for t in p["targets"])]
                self.assertEqual(users, [title])

    def test_the_line_below_cpu_memory_and_clock(self):
        net = _panel(NETWORK)["gridPos"]
        cpu = _panel("CPU % per Hypervisor")["gridPos"]
        self.assertEqual(net, {"x": 8, "y": cpu["y"] + cpu["h"], "w": 8, "h": 8})
        self.assertEqual(_panel(THROUGHPUT)["gridPos"], {"x": 0, "y": net["y"], "w": 8, "h": 8})
        self.assertEqual(_panel(PRESSURE)["gridPos"], {"x": 16, "y": net["y"], "w": 8, "h": 8})
        self.assertEqual(sorted(p["title"] for p in DASH["panels"] if p["gridPos"]["y"] == net["y"]),
                         sorted([THROUGHPUT, NETWORK, PRESSURE]))

    def test_throughput_queries_mirror_network(self):
        p = _panel(THROUGHPUT)
        self.assertEqual([(t["refId"], t["expr"], t["legendFormat"]) for t in p["targets"]], [
            ("A", _named(f"sum by (instance) (rate(node_disk_read_bytes_total{{{NVME_DEVICES}}}[5m]))"),
             "{{nodename}} read"),
            ("B", _named(f"0 - sum by (instance) (rate(node_disk_written_bytes_total{{{NVME_DEVICES}}}[5m]))"),
             "{{nodename}} write")])

    def test_throughput_axis_and_lines(self):
        p = _panel(THROUGHPUT)
        d = p["fieldConfig"]["defaults"]
        self.assertEqual(p["type"], "timeseries")
        self.assertEqual(d["unit"], "binBps")                         # bytes/s, IEC
        for k in ("min", "max", "thresholds"):
            self.assertNotIn(k, d)                                    # auto range, no thresholds
        self.assertNotIn("axisSoftMax", d["custom"])
        self.assertEqual((d["custom"]["lineWidth"], d["custom"]["fillOpacity"]), (1, 0))
        self.assertEqual(d["custom"]["stacking"], {"mode": "none"})
        self.assertEqual(p["fieldConfig"]["overrides"], _host_colours() + [_style("B", DASHED)])

    def test_pressure_queries_are_psi_some_per_resource(self):
        p = _panel(PRESSURE)
        self.assertEqual([(t["refId"], t["expr"], t["legendFormat"]) for t in p["targets"]], [
            (ref, _named(f'100 * rate(node_pressure_{res}_waiting_seconds_total{{job="proxmox-node"}}[5m])'),
             f"{{{{nodename}}}} {name}")
            for ref, res, name in (("A", "cpu", "CPU"), ("B", "memory", "memory"), ("C", "io", "I/O"))])

    def test_pressure_axis_and_lines(self):
        p = _panel(PRESSURE)
        d = p["fieldConfig"]["defaults"]
        self.assertEqual(p["type"], "timeseries")
        self.assertEqual((d["unit"], d["min"], d["custom"]["axisSoftMax"]), ("percent", 0, 10))
        self.assertNotIn("max", d)                                    # a soft max: up to 100 still shows
        self.assertNotIn("thresholds", d)
        self.assertEqual((d["custom"]["lineWidth"], d["custom"]["fillOpacity"]), (1, 0))
        self.assertEqual(d["custom"]["stacking"], {"mode": "none"})
        # colour = host; style = resource: CPU solid (no override), memory dashed, I/O dotted
        self.assertEqual(p["fieldConfig"]["overrides"], _host_colours() + [_style("B", DASHED), _style("C", DOTTED)])

    def test_every_line_of_the_row_below_the_stats_is_8_high(self):
        lines = {_panel(t)["gridPos"]["y"] for t in ("CPU % per Hypervisor", NETWORK,
                                                     "Temperature per Hypervisor (APU / NVMe)")}
        panels = [p for p in DASH["panels"] if p["gridPos"]["y"] in lines]
        self.assertEqual(len(panels), 9)
        self.assertEqual({p["gridPos"]["h"] for p in panels}, {8})


REVIEWER_ROW = "PR Reviewers (packaged reviewer"
LIST_CHANGES = "Gitea List Changes (1h) — per kind, collection, outcome"


def _row_panels(prefix):
    """The panels under the row whose title starts with `prefix`, up to the next row."""
    panels = DASH["panels"]
    start = next(i for i, p in enumerate(panels) if p["type"] == "row" and p["title"].startswith(prefix))
    out = []
    for p in panels[start + 1:]:
        if p["type"] == "row":
            break
        out.append(p)
    return out


class ReviewerRow(unittest.TestCase):
    """The PR Reviewers row reads the packaged reviewer (2026-12-20 cutover), never the stopped reviewbot, whose
    textfile stays on the nodes and kept the old panels reading "serving"."""

    def test_no_panel_reads_the_stopped_reviewbot(self):
        def walk(panels):  # a collapsed row carries its panels inside it
            for p in panels:
                yield p
                yield from walk(p.get("panels", []))
        for p in walk(DASH["panels"]):
            for target in p.get("targets", []):
                with self.subTest(p["title"]):
                    self.assertNotIn("reviewbot_", target.get("expr", ""))
                    self.assertNotIn('unit="reviewbot.service"', target.get("expr", ""))

    def test_the_row_reads_the_packaged_reviewer_and_its_journal(self):
        panels = _row_panels(REVIEWER_ROW)
        self.assertEqual([p["title"] for p in panels], [
            "Reviewers", "Reviews", "Failures", "Merges", "Queue",
            "Reviews by Result (1h) — per kind", "Merge Holds by Reason",
            "Queue Age — oldest pending, running review, PR list", "Reviews per Model — queued and active",
            LIST_CHANGES, "Reviewer Errors — reviewer journal (failures, warnings, refusals)"])
        for p in panels:
            for target in p["targets"]:
                with self.subTest(p["title"]):
                    if p["datasource"]["type"] == "loki":
                        self.assertIn('{job="host-journal", unit="reviewer.service"}', target["expr"])
                    else:
                        self.assertIn("reviewer_", target["expr"])

    def test_five_summary_tiles_at_most_and_no_activity_or_seat_timeline(self):
        # Owner, 2026-12-20: at most five summary tiles; the activity log and the seat/model timeline go.
        panels = _row_panels(REVIEWER_ROW)
        tiles = [p for p in panels if p["type"] == "stat"]
        self.assertLessEqual(len(tiles), 5)
        self.assertEqual(sum(p["gridPos"]["w"] for p in tiles), 24)    # one full-width line, no truncating
        self.assertFalse([p for p in panels if p["type"] == "state-timeline"])
        self.assertFalse([p for p in panels if "Activity" in p["title"]])
        reviewers = next(p for p in panels if p["title"] == "Reviewers")
        self.assertEqual([t["legendFormat"] for t in reviewers["targets"]], ["claude", "codex"])

    def test_reviewers_names_the_active_model_in_its_colour(self):
        # Owner, 2026-12-20: the model instead of OK - green the main one, orange the second, red none or down.
        reviewers = next(p for p in _row_panels(REVIEWER_ROW) if p["title"] == "Reviewers")
        self.assertEqual(len(reviewers["fieldConfig"]["overrides"]), 2)      # one per kind, zip cannot truncate
        self.assertNotIn("mappings", reviewers["fieldConfig"]["defaults"])  # nothing shared to shadow them
        for override, (main, second) in zip(reviewers["fieldConfig"]["overrides"],
                                             (("fable", "opus"), ("astra", "luna"))):
            options = next(pr["value"] for pr in override["properties"] if pr["id"] == "mappings")[0]["options"]
            with self.subTest(main):
                self.assertEqual({v: (o["text"], o["color"]) for v, o in options.items()},
                                 {"1": (main, "green"), "2": (second, "orange"), "0": ("no model", "red"),
                                  "-1": ("down", "red")})

    def test_model_order_matches_the_reviewers_configuration(self):
        # The tile re-derives the reviewer's model choice in this order; it must be the configured order.
        import re
        for host, models in (("reviewer-1", ("fable", "opus")), ("reviewer-2", ("astra", "luna"))):
            text = (ROOT / f"ansible/host_vars/{host}.yml").read_text(encoding="utf-8")
            configured = re.search(r"^pr_reviewer_llm_models:\s*\[([^\]]*)\]", text, re.M).group(1)
            with self.subTest(host):
                self.assertEqual(tuple(m.strip() for m in configured.split(",")), models)
        reviewers = next(p for p in _row_panels(REVIEWER_ROW) if p["title"] == "Reviewers")
        texts = [[o["text"] for o in next(pr["value"] for pr in ov["properties"] if pr["id"] == "mappings")[0]
                  ["options"].values()][:2] for ov in reviewers["fieldConfig"]["overrides"]]
        self.assertEqual(texts, [["fable", "opus"], ["astra", "luna"]])

    def test_reviews_per_model_trace_queued_and_active_on_the_active_model(self):
        p = next(p for p in _row_panels(REVIEWER_ROW) if p["title"] == "Reviews per Model — queued and active")
        self.assertEqual(p["type"], "timeseries")
        self.assertEqual([t["legendFormat"] for t in p["targets"]],
                         ["{{kind}} · {{model}} queued", "{{kind}} · {{model}} active"] * 2)
        for target, metric in zip(p["targets"], ["reviewer_pending", "reviewer_running_job_age_seconds"] * 2):
            with self.subTest(target["refId"]):
                self.assertIn(metric, target["expr"])
                if metric == "reviewer_running_job_age_seconds":
                    # Busy time from reviewer 0.3.1 first; the routing figure only from instances without it,
                    # gated per instance before aggregation, and the active averages keep two decimals.
                    measured, _, fallback = target["expr"].partition(" or ")
                    self.assertTrue(measured.startswith("sum by (kind, model) ((rate(reviewer_model_busy_seconds_total"))
                    self.assertIn(metric, fallback)
                    self.assertIn(") unless on (instance) reviewer_model_busy_seconds_total{", fallback)
                    override, = [o for o in p["fieldConfig"]["overrides"]
                                 if o["matcher"] == {"id": "byFrameRefID", "options": target["refId"]}]
                    self.assertEqual([{"id": "decimals", "value": 2}], override["properties"])
                self.assertIn('* on() group_right() ', target["expr"])
                self.assertIn('label_replace(', target["expr"])
        self.assertEqual(0, p["fieldConfig"]["defaults"]["decimals"])

    def test_gitea_list_changes_are_hourly_increases_like_reviews_by_result(self):
        # Reviewer 0.3.4's forge_list_changes_total{collection,outcome}, all four series at 0 from startup: the same
        # shape as Reviews by Result (an hourly increase per label set, `> 0`), on its own full-width line between
        # the half-width lines and the journal, which moves down by the panel's height.
        panels = _row_panels(REVIEWER_ROW)
        p = next(p for p in panels if p["title"] == LIST_CHANGES)
        result = next(p for p in panels if p["title"] == "Reviews by Result (1h) — per kind")
        self.assertEqual(p["type"], "timeseries")
        self.assertEqual(p["datasource"], result["datasource"])
        self.assertEqual([(t["refId"], t["expr"], t["legendFormat"]) for t in p["targets"]], [
            ("A", 'sum by (kind, collection, outcome) '
                  '(increase(reviewer_forge_list_changes_total{job="reviewer-node"}[1h])) > 0',
             "{{kind}} {{collection}} {{outcome}}")])
        self.assertEqual(p["fieldConfig"], result["fieldConfig"])          # unit short, 0 decimals, no overrides
        self.assertEqual(p["options"], result["options"])
        above = _panel("Reviews per Model — queued and active")["gridPos"]
        journal = _panel("Reviewer Errors — reviewer journal (failures, warnings, refusals)")["gridPos"]
        self.assertEqual(p["gridPos"], {"x": 0, "y": above["y"] + above["h"], "w": 24, "h": above["h"]})
        self.assertEqual((journal["x"], journal["y"], journal["w"]), (0, p["gridPos"]["y"] + p["gridPos"]["h"], 24))
        # The description dates the series and says what each outcome means, including the two effects a reader
        # sees elsewhere: a held pulls change already sets discovery_failed, an escalated statuses change moves the
        # merge hold from ci to error.
        for words in ("appear from reviewer 0.3.4 on", "the first change after a restart counts once the zero has been scraped",
                      "Held: the first two consecutive changes", "expected while CI jobs rerun",
                      "hold reason ci", "sets reviewer_discovery_failed to 1",
                      "Escalated: the third consecutive change", "reviewer_forge_errors_total",
                      "from reason ci to error"):
            with self.subTest(words):
                self.assertIn(words, p["description"])
        # Reviewer 0.3.4 exports the four series at 0 from startup: no caveat that increase() misses a first change.
        self.assertNotIn("can miss", p["description"])

    def test_every_live_state_read_is_fresh_only(self):
        # A stopped reviewer's textfile stays readable: a gauge read straight from it would freeze at its
        # last value (the seat at "serving"). Range counts need no gate (increase over a frozen counter is 0).
        live = ("Reviewers", "Queue", "Merge Holds by Reason", "Queue Age — oldest pending, running review, PR list",
                "Reviews per Model — queued and active")
        panels = {p["title"]: p for p in _row_panels(REVIEWER_ROW)}
        for name in live:
            for target in panels[name]["targets"]:
                with self.subTest(name):
                    self.assertIn("and on (instance) (time() - reviewer_export_timestamp_seconds", target["expr"])
                    self.assertIn('and on (instance) (reviewer_up{job="reviewer-node"} == 1)', target["expr"])

    def test_status_reads_freshness_and_decides_every_absence(self):
        for target in next(p for p in DASH["panels"] if p["title"] == "Reviewers")["targets"]:
            with self.subTest(target["legendFormat"]):
                self.assertIn("time() - reviewer_export_timestamp_seconds", target["expr"])
                self.assertIn('reviewer_seat_parked{job="reviewer-node",kind="' + target["legendFormat"], target["expr"])
                # every per-kind read is fresh-only, not just the liveness term
                k = target["legendFormat"]
                models = {"claude": ("fable", "opus"), "codex": ("astra", "luna")}[k]
                for selector in (f'reviewer_up{{job="reviewer-node",kind="{k}"}} == 1',
                                 f'reviewer_seat_parked{{job="reviewer-node",kind="{k}",seat="router"}}',
                                 *(f'reviewer_model_parked{{job="reviewer-node",kind="{k}",seat="router",model="{m}"}}'
                                   for m in models)):
                    self.assertIn(f"({selector} and on (instance) (time() - reviewer_export_timestamp_seconds",
                                  target["expr"])
                self.assertTrue(target["expr"].endswith("or on() vector(-1)"))

    def test_estate_health_no_data_stays_orange(self):
        # The reviewer helpers once redefined NO_DATA_MAP in red and silently recoloured these (ailab#2534).
        for name in ("Nodes Ready", "Workloads"):
            p = next(p for p in DASH["panels"] if p["title"] == name)
            colours = [m["options"]["-1"]["color"] for m in p["fieldConfig"]["defaults"]["mappings"]
                       if "-1" in m.get("options", {})]
            with self.subTest(name):
                self.assertEqual(colours, ["orange"])


if __name__ == "__main__":
    unittest.main()
