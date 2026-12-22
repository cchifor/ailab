"""What the AI Lab Fleet dashboard's two drive views RETURN, evaluated by promtool on synthetic series.

test_reporting_dashboard.py checks the panels' shape; this checks their answers. The queries are read from the
committed ConfigMap (which that test pins to the generator), $host expanded as Grafana expands the hidden
variable's All, and run as
`promql_expr_test`s by `promtool test rules` in the pinned Prometheus image scripts/rules-lint.sh uses
(Docker, no network), through the Local Drives PromQL test's harness. Pinned here:

  * disk latency: (Δ read time + Δ write time) / (Δ reads + Δ writes) in ms, one series per host labelled by
    host name; a host whose drive did nothing in the window has no series (not 0/0); a second drive on the host
    does not mix in;
  * disk usage, one panel for the three hosts: each host's pool used bytes (the pool's own figure), labelled by
    host; ONE capacity series, the max of the hosts' pool sizes; the consumer rows, per host, every guest's disk
    volumes (not its cloud-init drive) summed into its consumer group (each dev worker by name, ci-runners,
    registry, talos-cp, talos-workers for the agent nodes and relay workers, llm, other for the rest and for a
    vmid pve-exporter does not know), each on the host its volumes are on; a cloudlab guest that reuses a vmid
    does not rename an ailab one;
  * disk throughput: each host's bytes/s read (positive) and written (negative, as the network panel draws
    transmit) summed over its whole NVMe drives, a second drive included, its partitions and device-mapper layers
    left out; named by host;
  * pressure stall: 100 x the 5-minute rate of each host's CPU, memory and I/O "some" stall counters, named by
    host;
  * the Workloads tile's flux value: Ready, Unknown and suspended objects are not failed (a suspended object's
    Ready=False is frozen from before the suspend), of every object with a Ready condition;
  * Gitea List Changes: reviewer 0.3.4's held and escalated list changes in the last hour, one line per kind,
    collection and outcome, exact from the series' startup 0 (the first change after a restart counts); a flat
    counter, at 0 or not, draws no line.

Needs docker (fails closed without it, like rules-lint.sh).

    python3 -m unittest discover -s scripts/tests -p "test_reporting_dashboard_promql.py" -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

# The harness lives beside this file; on the path also when run as scripts.tests.<module> from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_local_drives_dashboard_promql import Series, _image, sample  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DASH = json.loads(json.loads((ROOT / "kubernetes/apps/infrastructure/monitoring/reporting-dashboard.yaml")
                             .read_text(encoding="utf-8"))["data"]["reporting.json"])

GiB = 1073741824
H1, H2, H3 = "192.168.0.2:9100", "192.168.0.3:9100", "192.168.0.4:9100"
R1, R2 = "192.168.0.24:9100", "192.168.0.25:9100"   # reviewer-1 (claude), reviewer-2 (codex)
MiB = 1048576
ALL = "(ai-node1|ai-node2|ai-node3)"    # what Grafana puts for the hidden $host variable's All
# Each host's pool used % and size; ai-node3's pool is one GiB bigger, so the capacity line must be the max.
USED_PCT = {"ai-node1": 20, "ai-node2": 30, "ai-node3": 40}
POOL_GIB = {"ai-node1": 1755, "ai-node2": 1755, "ai-node3": 1756}


def expr(title_prefix, ref="A", host=None):
    p = next(p for p in DASH["panels"] if p["title"].startswith(title_prefix))
    e = next(t["expr"] for t in p["targets"] if t["refId"] == ref)
    return e.replace("$host", host) if host else e


def estate():
    """Three hosts, 70 one-minute samples (0-69m)."""
    s = Series()
    for inst, node in ((H1, "ai-node1"), (H2, "ai-node2"), (H3, "ai-node3")):
        s.add("node_uname_info", {"job": "proxmox-node", "instance": inst, "nodename": node}, "1x70")
        pool = {"job": "proxmox-node", "instance": inst, "pool": "pve/data"}
        s.add("pve_thin_pool_size_bytes", pool, f"{POOL_GIB[node] * GiB}x70")
        s.add("pve_thin_pool_data_percent", pool, f"{USED_PCT[node]}x70")

    # Drive counters, per minute. ai-node1: 600 reads at 1 ms and 1200 writes at 10 ms -> 12.6 s / 1800 = 7 ms;
    # its second drive (nvme1n1) is slow and must not count. ai-node2: idle. ai-node3: reads only, 0.5 ms each.
    def drive(inst, dev, reads, read_s, writes, write_s):
        L = {"job": "proxmox-node", "instance": inst, "device": dev}
        s.add("node_disk_reads_completed_total", L, f"0+{reads}x69")
        s.add("node_disk_read_time_seconds_total", L, f"0+{read_s}x69")
        s.add("node_disk_writes_completed_total", L, f"0+{writes}x69")
        s.add("node_disk_write_time_seconds_total", L, f"0+{write_s}x69")
    drive(H1, "nvme0n1", 600, 0.6, 1200, 12)
    drive(H1, "nvme1n1", 10, 5, 10, 5)
    drive(H2, "nvme0n1", 0, 0, 0, 0)
    drive(H3, "nvme0n1", 600, 0.3, 0, 0)

    # Bytes per minute. ai-node1: nvme0n1 reads 1 MiB/s and writes 2 MiB/s, a second drive (nvme1n1) reads 64 KiB/s;
    # its partition and a device-mapper volume carry the same bytes again and must not count. ai-node2 writes
    # 0.5 MiB/s and reads nothing. ai-node3 has no disk byte counters.
    def disk_bytes(inst, dev, read_per_s, written_per_s):
        L = {"job": "proxmox-node", "instance": inst, "device": dev}
        s.add("node_disk_read_bytes_total", L, f"0+{read_per_s * 60}x69")
        s.add("node_disk_written_bytes_total", L, f"0+{written_per_s * 60}x69")
    disk_bytes(H1, "nvme0n1", MiB, 2 * MiB)
    disk_bytes(H1, "nvme1n1", 65536, 0)
    disk_bytes(H1, "nvme0n1p3", 10 * MiB, 10 * MiB)
    disk_bytes(H1, "dm-3", 10 * MiB, 10 * MiB)
    disk_bytes(H2, "nvme0n1", 0, MiB // 2)

    # Pressure stall "some", seconds stalled per minute: 0.6 = 1%, 1.2 = 2%, 3 = 5%, 6 = 10%, 0.06 = 0.1%.
    def psi(inst, cpu, memory, io):
        L = {"job": "proxmox-node", "instance": inst}
        s.add("node_pressure_cpu_waiting_seconds_total", L, f"0+{cpu}x69")
        s.add("node_pressure_memory_waiting_seconds_total", L, f"0+{memory}x69")
        s.add("node_pressure_io_waiting_seconds_total", L, f"0+{io}x69")
    psi(H1, 0.6, 1.2, 3)
    psi(H2, 0, 0.06, 0.6)
    psi(H3, 6, 0, 0)

    guests = (("qemu/4101", "ci-runner-1", "ai-node1"), ("qemu/4104", "ci-runner-4", "ai-node1"),
              ("qemu/4201", "dev-worker-1", "ai-node1"), ("qemu/4204", "dev-worker-3", "ai-node1"),
              ("lxc/5004", "registry", "ai-node1"), ("qemu/4301", "talos-agent-node-1", "ai-node1"),
              ("qemu/4102", "ci-runner-2", "ai-node2"),
              ("qemu/4003", "talos-cp3", "ai-node3"), ("qemu/4303", "talos-agent-node-3", "ai-node3"),
              ("qemu/4304", "relay-worker-1", "ai-node3"), ("qemu/4501", "reviewer-1", "ai-node3"),
              ("lxc/5003", "ai-llm-3", "ai-node3"))
    for gid, name, node in guests:
        s.add("pve_guest_info", {"job": "pve-exporter", "id": gid, "name": name, "node": node,
                                 "type": gid.split("/")[0]}, "1x70")
    # cloudlab's exporter reuses vmid 4101
    s.add("pve_guest_info", {"job": "cloud-pve", "id": "qemu/4101", "name": "cloud-ci-1", "node": "cloud1",
                             "type": "qemu"}, "1x70")

    def lv(inst, name, vmid, alloc):
        s.add("pve_thin_lv_allocated_bytes", {"job": "proxmox-node", "instance": inst, "pool": "pve/data", "lv": name,
                                              "vmid": vmid}, f"{alloc}x70")
    lv(H1, "vm-4101-disk-0", "4101", 100 * GiB)
    lv(H1, "vm-4101-cloudinit", "4101", 393216)                 # not a disk: left out
    lv(H1, "vm-4104-disk-0", "4104", 50 * GiB)
    lv(H1, "vm-4201-disk-0", "4201", 30 * GiB)
    lv(H1, "vm-4201-disk-1", "4201", 100 * GiB)
    lv(H1, "vm-4204-disk-1", "4204", 20 * GiB)
    lv(H1, "vm-5004-disk-0", "5004", 5 * GiB)
    lv(H1, "vm-4301-disk-0", "4301", 40 * GiB)
    lv(H2, "vm-4102-disk-0", "4102", 77 * GiB)                  # ai-node2's: its own row, not ai-node1's
    lv(H3, "vm-4003-disk-0", "4003", 60 * GiB)
    lv(H3, "vm-4303-disk-0", "4303", 40 * GiB)
    lv(H3, "vm-4304-disk-0", "4304", 30 * GiB)
    lv(H3, "vm-4501-disk-0", "4501", 6 * GiB)
    lv(H3, "vm-4999-disk-0", "4999", 2 * GiB)                   # a vmid pve-exporter does not know
    lv(H3, "vm-5003-disk-0", "5003", 9 * GiB)

    # Flux objects for the Workloads tile: Ready, mid-reconcile (Unknown), really failed, and two parked with
    # `suspend: true` - one whose Ready condition froze at False when it was suspended (relay-k8s-1, 2026-12-09:
    # Flux no longer updates a suspended object's status) and one that never had a Ready condition.
    def flux(name, **labels):
        s.add("gotk_resource_info", {"job": "kube-state-metrics", "customresource_kind": "Kustomization",
                                     "name": name, **labels}, "1x70")
    flux("ok", ready="True", suspended="false")
    flux("reconciling", ready="Unknown", suspended="false")
    flux("broken", ready="False", suspended="false")
    flux("parked-stale-false", ready="False", suspended="true")
    flux("parked-no-condition", suspended="true")

    # The packaged reviewer (PR Reviewers row): reviewer-1 is claude, reviewer-2 is codex. Every branch of the
    # Reviewers tile, the active model (1 main, 2 second, 0 no model, -1 down), by time:
    #   claude  fable at 30 m; no model at 45 m (its router seat parks 41-55 m); opus at 59 m (fable parks 57-62 m,
    #           the seat open again); down at 68 m (reviewer_up reads 0 from 65 m, its export still fresh). One
    #           review runs 58-62 m.
    #   codex   luna at 12 m (astra parks 10-14 m, one review runs 11-13 m); astra at 17 m (only luna parks,
    #           16-19 m); astra at 22 m; no model at 30 m (the seat parks 25-35 m; a review runs 29-32 m) and at
    #           37 m (both models park
    #           36-39 m while the seat reads open); down at 60 m: its export froze at 40 m (the process gone, the
    #           textfile left), though reviewer_up still reads 1. 3 heads wait from 21 m.
    #   Queue: 3 heads wait on codex from 21 m; at 60 m only claude is live (0); at 68 m neither is (no data).
    spec = {"claude": {"up": "1x64 0x6", "discovery": "30x50 900x20", "oldest": "0x70", "queued": "0x70",
                       "parked": "0x40 1x15 0x15", "running": "0x57 90x5 0x8",
                       "models": {"fable": "0x56 1x6 0x8", "opus": "0x70"}},
            "codex": {"up": "1x70", "discovery": "30x70", "oldest": "0x20 4000x50", "queued": "0x20 3x50",
                      "parked": "0x24 1x10 0x36", "running": "0x10 30x2 0x14 60x3 0x38",
                      "models": {"astra": "0x9 1x4 0x20 1x3 0x30", "luna": "0x15 1x3 0x15 1x3 0x30"},
                      "busy": {"astra": "0+12x69", "luna": "0x70"}}}
    live = {}
    for inst, kind, name in ((R1, "claude", "reviewer-1"), (R2, "codex", "reviewer-2")):
        L = live[kind] = {"job": "reviewer-node", "instance": inst, "kind": kind, "exported_instance": name}
        k = spec[kind]
        s.add("reviewer_up", L, k["up"])
        s.add("reviewer_discovery_age_seconds", {**L, "forge": "gitea", "repo": "cchifor/ailab"}, k["discovery"])
        s.add("reviewer_oldest_pending_age_seconds", L, k["oldest"])
        s.add("reviewer_pending", L, k["queued"])
        s.add("reviewer_seat_parked", {**L, "seat": "router"}, k["parked"])
        s.add("reviewer_running_job_age_seconds", L, k["running"])
        for model, values in k["models"].items():
            s.add("reviewer_model_parked", {**L, "seat": "router", "model": model}, values)
        # Reviewer 0.3.1 exports busy time per model; codex runs it here, claude stays on 0.3.0 (routing fallback).
        for model, values in k.get("busy", {}).items():
            s.add("reviewer_model_busy_seconds_total", {**L, "seat": "router", "model": model}, values)
    # A frozen leftover claude instance (its process gone, the file left) with a stale queue and a parked seat: it
    # must not move the live claude off fable at 30 m, nor add its queue.
    R3 = "192.168.0.26:9100"
    old = {"job": "reviewer-node", "instance": R3, "kind": "claude", "exported_instance": "reviewer-1-old"}
    s.add("reviewer_up", old, "1x70")
    s.add("reviewer_oldest_pending_age_seconds", old, "9999x70")
    s.add("reviewer_discovery_age_seconds", {**old, "forge": "gitea", "repo": "cchifor/ailab"}, "9999x70")
    s.add("reviewer_pending", old, "7x70")
    s.add("reviewer_seat_parked", {**old, "seat": "router"}, "1x70")
    # Reviewer 0.3.4's Gitea list changes. The reviewer exports all four {collection, outcome} series at 0 from
    # startup (here t=0), so every change counts, the first included. claude: held CI-status changes at 10 m and
    # 20 m; escalated CI-status changes at 30 m and 40 m. codex: held open-PR changes, one at 5 m and two at 10 m.
    # Every other live series stays at 0. The frozen leftover claude instance's held CI-status count stays at 4.
    changes = {("claude", "statuses", "held"): "0x9 1x9 2x50",
               ("claude", "statuses", "escalated"): "0x29 1x9 2x30",
               ("codex", "pulls", "held"): "0x4 1x4 3x60"}
    for kind in ("claude", "codex"):
        for collection in ("statuses", "pulls"):
            for outcome in ("held", "escalated"):
                s.add("reviewer_forge_list_changes_total",
                      {**live[kind], "collection": collection, "outcome": outcome},
                      changes.get((kind, collection, outcome), "0x70"))
    s.add("reviewer_forge_list_changes_total", {**old, "collection": "statuses", "outcome": "held"}, "4x70")
    s.add("reviewer_export_timestamp_seconds", {"job": "reviewer-node", "instance": R3}, "0x70")
    s.add("reviewer_export_timestamp_seconds", {"job": "reviewer-node", "instance": R1}, "0+60x69")
    s.add("reviewer_export_timestamp_seconds", {"job": "reviewer-node", "instance": R2}, "0+60x40 2400x29")
    return s.items


def expr_tests():
    lat = "Disk Latency per Hypervisor"
    use = "Disk Usage by Consumer"
    tput = "Disk Throughput per Hypervisor"
    psi = "Pressure Stall per Hypervisor"
    h1, h2, h3 = ({"instance": i, "nodename": n} for i, n in ((H1, "ai-node1"), (H2, "ai-node2"), (H3, "ai-node3")))
    n1, n2, n3 = {"nodename": "ai-node1"}, {"nodename": "ai-node2"}, {"nodename": "ai-node3"}
    return [
        ("latency, ms", f"round({expr(lat)}, 0.001)", "60m",
         [sample({"instance": H1, "nodename": "ai-node1"}, 7), sample({"instance": H3, "nodename": "ai-node3"}, 0.5)]),
        ("pool used per host", expr(use, "A", ALL), "60m",
         [sample({"nodename": n}, USED_PCT[n] / 100 * (POOL_GIB[n] * GiB)) for n in USED_PCT]),
        ("one capacity line, the max over the hosts", expr(use, "B", ALL), "60m", [sample({}, 1756 * GiB)]),
        ("disk read, bytes/s", f"round({expr(tput, 'A')})", "60m",
         [sample(h1, MiB + 65536), sample(h2, 0)]),
        ("disk write, bytes/s, negative", f"round({expr(tput, 'B')})", "60m",
         [sample(h1, -2 * MiB), sample(h2, -(MiB // 2))]),
        ("pressure CPU, percent", f"round({expr(psi, 'A')}, 0.001)", "60m",
         [sample(h1, 1), sample(h2, 0), sample(h3, 10)]),
        ("pressure memory, percent", f"round({expr(psi, 'B')}, 0.001)", "60m",
         [sample(h1, 2), sample(h2, 0.1), sample(h3, 0)]),
        ("pressure I/O, percent", f"round({expr(psi, 'C')}, 0.001)", "60m",
         [sample(h1, 5), sample(h2, 1), sample(h3, 0)]),
        ("consumer rows", expr(use, "C", ALL), "60m",
         [sample({**n1, "consumer": "ci-runners"}, 150 * GiB), sample({**n1, "consumer": "dev-worker-1"}, 130 * GiB),
          sample({**n1, "consumer": "dev-worker-3"}, 20 * GiB), sample({**n1, "consumer": "registry"}, 5 * GiB),
          sample({**n1, "consumer": "talos-workers"}, 40 * GiB),
          sample({**n2, "consumer": "ci-runners"}, 77 * GiB),
          sample({**n3, "consumer": "talos-cp"}, 60 * GiB), sample({**n3, "consumer": "talos-workers"}, 70 * GiB),
          sample({**n3, "consumer": "other"}, 8 * GiB), sample({**n3, "consumer": "llm"}, 9 * GiB)]),
        # Not failed = Ready, Unknown, or suspended (parked on purpose, its status frozen); "of" = every object
        # with a Ready condition. The really failed one keeps the tile below its total.
        ("flux tile: a suspended object is not failed", expr("Workloads", "R0"), "60m", [sample({"of": "4"}, 3)]),
        ("flux tile total", expr("Workloads", "T0"), "60m", [sample({}, 4)]),
        # Reviewers tile, R0 claude and R1 codex: the active model - 1 main, 2 second, 0 none, -1 down.
        ("reviewers: claude on fable, though a frozen leftover claude instance has a parked seat",
         expr("Reviewers", "R0"), "30m", [sample({}, 1)]),
        ("reviewers: claude has no model while its seat is parked", expr("Reviewers", "R0"), "45m",
         [sample({}, 0)]),
        ("reviewers: claude on opus while fable is parked", expr("Reviewers", "R0"), "59m", [sample({}, 2)]),
        ("reviewers: claude down when reviewer_up reads 0", expr("Reviewers", "R0"), "68m", [sample({}, -1)]),
        ("reviewers: codex on luna while astra is parked", expr("Reviewers", "R1"), "12m", [sample({}, 2)]),
        ("reviewers: codex stays on astra while only luna is parked", expr("Reviewers", "R1"), "17m",
         [sample({}, 1)]),
        ("reviewers: codex on astra", expr("Reviewers", "R1"), "22m", [sample({}, 1)]),
        ("reviewers: codex has no model while both models are parked and the seat reads open",
         expr("Reviewers", "R1"), "37m", [sample({}, 0)]),
        ("reviewers: codex has no model while its seat is parked", expr("Reviewers", "R1"), "30m",
         [sample({}, 0)]),
        ("reviewers: codex down on a frozen export, though reviewer_up still reads 1", expr("Reviewers", "R1"),
         "60m", [sample({}, -1)]),
        # Reviews per model, queued (A claude, C codex) and active (B, D), on the active model's line.
        ("per model: codex's 3 queued heads on astra", expr("Reviews per Model", "C"), "22m",
         [sample({"kind": "codex", "model": "astra"}, 3)]),
        ("per model: codex's queue on no model while its seat is parked", expr("Reviews per Model", "C"), "30m",
         [sample({"kind": "codex", "model": "no model"}, 3)]),
        ("per model: no codex line while it is down", expr("Reviews per Model", "C"), "60m", []),
        # Active is measured where 0.3.1 exports busy time: 12 busy seconds a minute on astra is 0.2 reviews in
        # progress on average, and luna's 0 replaces the routing guess for the same line.
        ("per model: codex's active reviews are busy time per model",
         f"round({expr('Reviews per Model', 'D')}, 0.001)", "12m",
         [sample({"kind": "codex", "model": "astra"}, 0.2), sample({"kind": "codex", "model": "luna"}, 0)]),
        # A review running while the seat is parked: the routing figure would put it on "no model", a label set
        # with no busy-time twin, so only the per-instance gate keeps it from being counted twice.
        ("per model: no routing line beside busy time while the seat is parked and a review runs",
         f"round({expr('Reviews per Model', 'D')}, 0.001)", "30m",
         [sample({"kind": "codex", "model": "astra"}, 0.2), sample({"kind": "codex", "model": "luna"}, 0)]),
        ("per model: codex's empty queue on luna while astra is parked", expr("Reviews per Model", "C"), "12m",
         [sample({"kind": "codex", "model": "luna"}, 0)]),
        ("per model: codex's queue on no model while both models are parked", expr("Reviews per Model", "C"),
         "37m", [sample({"kind": "codex", "model": "no model"}, 3)]),
        ("per model: claude's running review on opus while fable is parked", expr("Reviews per Model", "B"), "59m",
         [sample({"kind": "claude", "model": "opus"}, 1)]),
        ("per model: claude idle on fable, the leftover instance's queue left out", expr("Reviews per Model", "A"),
         "30m", [sample({"kind": "claude", "model": "fable"}, 0)]),
        # Queue: live reviewers only; no data, not a frozen count, when none is live.
        ("queue: heads waiting on live reviewers", expr("Queue"), "30m", [sample({}, 3)]),
        ("queue: a frozen reviewer's queue drops out", expr("Queue"), "60m", [sample({}, 0)]),
        ("queue: no data when no reviewer is live", expr("Queue"), "68m", [sample({}, -1)]),
        # Gitea list changes in the last hour, one line per kind, collection and outcome. Exact counts, no round():
        # every series starts at 0 from startup, so increase() extrapolates nothing and counts each series' first
        # change. A flat series (the ones still at 0, the frozen leftover at 4) draws no line and adds nothing.
        ("list changes: held and escalated per kind and collection", expr("Gitea List Changes"), "60m",
         [sample({"kind": "claude", "collection": "statuses", "outcome": "held"}, 2),
          sample({"kind": "claude", "collection": "statuses", "outcome": "escalated"}, 2),
          sample({"kind": "codex", "collection": "pulls", "outcome": "held"}, 3)]),
        ("list changes: the first change after startup counts", expr("Gitea List Changes"), "5m",
         [sample({"kind": "codex", "collection": "pulls", "outcome": "held"}, 1)]),
        ("list changes: no line before any change", expr("Gitea List Changes"), "4m", []),
    ]


class FleetDrivePromQL(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("docker"):
            raise AssertionError("no docker: these tests run promtool in the image rules-lint.sh pins")
        image = _image()
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode != 0:
            for _ in range(3):
                if subprocess.run(["docker", "pull", "-q", image], capture_output=True, timeout=600).returncode == 0:
                    break
            else:
                raise AssertionError(f"could not pull {image} after 3 attempts")

    def test_queries_answer_as_expected(self):
        tests = [{"expr": e, "eval_time": at, "exp_samples": exp} for _, e, at, exp in expr_tests()]
        doc = {"rule_files": [], "evaluation_interval": "1m",
               "tests": [{"interval": "1m", "input_series": estate(), "promql_expr_test": tests}]}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "fleet.test.yaml").write_text(yaml.safe_dump(doc, sort_keys=False, width=100000),
                                                     encoding="utf-8")
            # As rules-lint.sh: the temp dir is 0700 and the image runs promtool as `nobody`.
            os.chmod(d, 0o755)
            os.chmod(Path(d) / "fleet.test.yaml", 0o644)
            proc = subprocess.run(
                ["docker", "run", "--rm", "--network", "none", "-v", f"{d}:/t:ro", "--entrypoint", "promtool",
                 _image(), "test", "rules", "/t/fleet.test.yaml"],
                capture_output=True, text=True, timeout=600)
        self.assertEqual(proc.returncode, 0, (proc.stdout + proc.stderr)[-6000:])
        self.assertIn("SUCCESS", proc.stdout)


if __name__ == "__main__":
    unittest.main()
