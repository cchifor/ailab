#!/usr/bin/env python3
"""Behavioural tests for gitea-runner-reap.py (the job-boundary leftover reaper).

Runs ON the live runner VMs (runner-scripts workflow) as `runner`, the user act_runner runs as. Nothing
may touch real host state: /proc, the cgroup tree, journalctl, docker, systemctl, logger and every
signal are injected fakes, os.kill is patched to raise, and every fixture PID is above the kernel's
pid_max, so even a broken patch could not signal a real process.

Usage: python3 ansible/roles/gitea_runner/tests/test-reap.py   (exit 0 = pass)
"""
import datetime
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "files" / "gitea-runner-reap.py"
ENV_TEMPLATE = HERE.parent / "templates" / "gitea-runner-reclaim.env.j2"

BTIME = 1_700_000_000          # epoch of boot
NOW_BOOT = 50_000.0            # seconds since boot at "now"
NOW = BTIME + NOW_BOOT
CLK = 100
P = 9_000_000                  # > pid_max (4194304): no fixture PID can name a real process
MAINPID = P + 100
SERVICE = "gitea-act-runner.service"
WORKDIR = "/home/runner/act-runner/work"
TZ = datetime.timezone(datetime.timedelta(hours=3))
# Verbatim from cloud-ci-9's journal on 2026-10-12: the format fixture.
CAPTURED = ('time="2026-10-12T13:56:15+03:00" level=info msg="task 434665 repo is cchifor/platform '
            'https://github.com https://git.chifor.me"')


def task_msg(boot_s, task=4242, repo="cchifor/platform"):
    t = datetime.datetime.fromtimestamp(BTIME + boot_s, TZ).strftime("%Y-%m-%dT%H:%M:%S%z")
    return f'time="{t[:-2]}:{t[-2:]}" level=info msg="task {task} repo is {repo} https://github.com https://git.chifor.me"'


def iso(boot_s):
    return datetime.datetime.fromtimestamp(BTIME + boot_s, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


FAKE_JOURNALCTL = r'''#!/usr/bin/env python3
import json, os, sys
d = os.environ["FX"]
open(os.path.join(d, "journalctl.args"), "a").write(json.dumps(sys.argv[1:]) + "\n")
if "--after-cursor" in sys.argv and os.path.exists(os.path.join(d, "cursor.fail")):
    sys.exit(1)
cp = os.path.join(d, "journal.calls"); n = int(open(cp).read()) if os.path.exists(cp) else 0
open(cp, "w").write(str(n + 1))
batches = json.load(open(os.path.join(d, "journal.json")))
for e in batches[min(n, len(batches) - 1)]:
    print(json.dumps(e))
'''

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
d = os.environ["FX"]; a = sys.argv[1:]
open(os.path.join(d, "docker.log"), "a").write(" ".join(a) + "\n")
fx = json.load(open(os.path.join(d, "docker.json")))
def save(): json.dump(fx, open(os.path.join(d, "docker.json"), "w"))
# rm_slow ids: dockerd is still removing them when the CLI is killed. They stay listed for the first `ps` after
# the rm (the reaper's re-list), and are gone from the next docker call on (the next tick).
if fx.get("dying") and fx.get("dying_seen"):
    fx["containers"] = [c for c in fx["containers"] if c["Id"] not in fx["dying"]]; fx["dying"] = []; save()
def out(x): print(json.dumps(x))
def labelled(c, f):
    k, _, v = f.partition("=")
    labels = c["Config"]["Labels"] or {}
    return k in labels and (not v or labels[k] == v)
if a[:1] == ["ps"] and fx.get("ps_fail"): sys.exit(1)
if a[:1] == ["ps"]:
    fl = [a[i + 1][len("label="):] for i, x in enumerate(a) if x == "--filter" and a[i + 1].startswith("label=")]
    print("\n".join(c["Id"] for c in fx["containers"] if all(labelled(c, f) for f in fl)))
    if fx.get("dying") and not fl: fx["dying_seen"] = True; save()
elif a[:1] == ["inspect"]:
    if fx.get("inspect_fail"): sys.exit(1)
    out([c for c in fx["containers"] if c["Id"] in a[1:]])
elif a[:1] == ["rm"]:
    # one call, many ids: the ids not in rm_fail are removed (as docker does), the call exits 1 if any failed
    ids = [i for i in a[1:] if not i.startswith("-")]
    bad = [i for i in ids if i in fx.get("rm_fail", [])]
    slow = [i for i in ids if i in fx.get("rm_slow", [])]
    fx["containers"] = [c for c in fx["containers"] if c["Id"] not in ids or c["Id"] in bad or c["Id"] in slow]
    if slow: fx["dying"], fx["dying_seen"] = slow, False
    if fx.get("ps_fail_after_rm"): fx["ps_fail"] = True
    json.dump(fx, open(os.path.join(d, "docker.json"), "w"))
    if bad or fx.get("rm_exit_all"): sys.exit(1)
elif a[:2] == ["network", "ls"]: print("\n".join(n["Id"] for n in fx["networks"]))
elif a[:2] == ["network", "inspect"]: out([n for n in fx["networks"] if n["Id"] in a[2:] or n["Name"] in a[2:]])
elif a[:2] == ["volume", "ls"]: print("\n".join(v["Name"] for v in fx["volumes"]))
elif a[:2] == ["volume", "inspect"]: out([v for v in fx["volumes"] if v["Name"] in a[2:]])
# `then`: once the n-th call starting with `after` has answered, the fixture becomes `set` (a change that
# lands between two of the reaper's docker calls)
t = fx.get("then")
if t and a[:len(t["after"])] == t["after"]:
    cp = os.path.join(d, "then.calls"); n = (int(open(cp).read()) if os.path.exists(cp) else 0) + 1
    open(cp, "w").write(str(n))
    if n == t["n"]:
        json.dump(dict(fx, **t["set"], then=None), open(os.path.join(d, "docker.json"), "w"))
'''


class Fx:
    def __init__(self, root):
        self.root = Path(root)
        self.proc = self.root / "proc"; self.proc.mkdir()
        (self.proc / "stat").write_text(f"cpu 1 2 3\nbtime {BTIME}\n")
        self.cg = self.root / "cg" / "system.slice" / SERVICE; self.cg.mkdir(parents=True)
        (self.cg / "cgroup.procs").write_text("")
        self.bin = self.root / "bin"; self.bin.mkdir()
        self.boot_id = self.root / "boot_id"; self.boot_id.write_text("0123456789abcdef0123456789abcdef\n")
        (self.root / "config.yaml").write_text("runner:\n  capacity: 1\n")
        self.textfile = self.root / "textfile"; self.textfile.mkdir()
        self.journal([[]]); self.docker()
        (self.bin / "journalctl").write_text(FAKE_JOURNALCTL)
        (self.bin / "docker").write_text(FAKE_DOCKER)
        (self.bin / "systemctl").write_text(f"#!/usr/bin/env bash\necho {MAINPID}\n")
        (self.bin / "logger").write_text('#!/usr/bin/env bash\nshift 3; printf "%s\\n" "$*" >> "$FX/logger.log"\n')
        (self.bin / "kill").write_text('#!/usr/bin/env bash\nprintf "%s %s\\n" "$1" "$2" >> "$FX/kill.log"\n')
        for f in self.bin.iterdir():
            f.chmod(0o755)
        self.add_proc(MAINPID, 1, 1000, comm="act_runner")

    def add_proc(self, pid, ppid, start_boot, state="S", comm="sleep", in_cgroup=True, cpu=0):
        d = self.proc / str(pid); d.mkdir(exist_ok=True)
        rest = [state, str(ppid)] + ["0"] * 9 + [str(cpu), "0"] + ["0"] * 6 + [str(int(start_boot * CLK))] + ["0"] * 5
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(rest) + "\n")
        (d / "comm").write_text(comm + "\n")
        (d / "cmdline").write_text(comm + "\0--port=4786\0--token\0hunter2\0")
        if in_cgroup:
            with open(self.cg / "cgroup.procs", "a") as fh:
                fh.write(f"{pid}\n")

    def journal(self, batches):
        (self.root / "journal.json").write_text(json.dumps(batches))

    def entry(self, boot_s, mono_lag=0.2, msg=None, cursor=None):
        return {"MESSAGE": msg or task_msg(boot_s), "_PID": str(MAINPID), "_COMM": "act_runner",
                "_BOOT_ID": "0123456789abcdef0123456789abcdef",
                "__MONOTONIC_TIMESTAMP": str(int((boot_s + mono_lag) * 1e6)),
                "__CURSOR": cursor or f"s=1;i={int(boot_s)}"}

    def docker(self, containers=(), networks=(), volumes=(), inspect_fail=False, then=None, rm_fail=(),
               rm_exit_all=False, ps_fail_after_rm=False, rm_slow=()):
        (self.root / "docker.json").write_text(json.dumps(
            {"containers": list(containers), "networks": list(networks), "volumes": list(volumes),
             "inspect_fail": inspect_fail, "then": then, "rm_fail": list(rm_fail),
             "rm_exit_all": rm_exit_all, "ps_fail_after_rm": ps_fail_after_rm,
             "rm_slow": list(rm_slow)}))

    def env(self, **over):
        e = {"FX": str(self.root), "GITEA_RECLAIM_ENV_FILE": "/nonexistent",
             "GITEA_RUNNER_SERVICE": SERVICE, "GITEA_RUNNER_WORKDIR_PARENT": WORKDIR,
             "GITEA_RUNNER_CONFIG_DIR": str(self.root), "GITEA_RUNNER_JOB_TIMEOUT": "3h",
             "GITEA_REAP_MODE": "log", "GITEA_REAP_TERM_WAIT_SEC": "0", "GITEA_REAP_STATE": str(self.root / "state.json"),
             "GITEA_RECLAIM_BEACON": "1", "GITEA_RECLAIM_TEXTFILE_DIR": str(self.textfile),
             "GITEA_CLEANUP_PEER_SERVICES": "none", "GITEA_CLEANUP_INFRA_EXCLUDE_RE": "buildkit|buildx",
             "GITEA_REAP_PROC_ROOT": str(self.proc), "GITEA_REAP_CGROUP_ROOT": str(self.root / "cg"),
             "GITEA_REAP_SYSTEMCTL": str(self.bin / "systemctl"), "GITEA_REAP_JOURNALCTL": str(self.bin / "journalctl"),
             "GITEA_REAP_DOCKER": str(self.bin / "docker"), "GITEA_REAP_LOGGER": str(self.bin / "logger"),
             "GITEA_REAP_KILL_CMD": str(self.bin / "kill"), "GITEA_REAP_BOOT_ID_FILE": str(self.boot_id),
             "GITEA_REAP_NOW": str(NOW), "GITEA_REAP_CLK_TCK": str(CLK)}
        e.update(over)
        return e

    def load(self, **over):
        env = self.env(**over)
        p = mock.patch.dict(os.environ, env)
        p.start()
        try:
            spec = importlib.util.spec_from_file_location(f"reap_{id(self)}_{len(os.listdir(self.root))}", SCRIPT)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        finally:
            p.stop()
        return mod, env

    def run(self, **over):
        mod, env = self.load(**over)
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError("a real signal was sent")):
            return mod.main()

    def text(self, name):
        p = self.root / name
        return p.read_text() if p.exists() else ""

    def kills(self):
        return [tuple(int(x) for x in l.split()) for l in self.text("kill.log").splitlines()]

    def state(self):
        return json.loads(self.text("state.json") or "{}")

    def prom(self):
        p = self.textfile / "gitea_runner_reap.prom"
        return p.read_text() if p.exists() else ""

    def would(self):
        return [l for l in self.text("logger.log").splitlines() if l.startswith("would-reap")]


def ctr(cid, name, created, started, image="alpine", labels=None, mounts=(), networks=(), restarts=0):
    return {"Id": cid, "Name": "/" + name, "Created": iso(created), "RestartCount": restarts,
            "State": {"StartedAt": iso(started) if started is not None else "0001-01-01T00:00:00Z"},
            "Config": {"Image": image, "Labels": labels or {}}, "Mounts": list(mounts),
            "NetworkSettings": {"Networks": {n: {} for n in networks}}}


def compose(project, service, workdir=WORKDIR + "/abc/hostexecutor"):
    return {"com.docker.compose.project": project, "com.docker.compose.service": service,
            "com.docker.compose.project.working_dir": workdir}


def k3d(cluster=None, role="registry"):
    """The labels k3d puts on what it creates; a cluster's members also carry k3d.cluster."""
    labels = {"app": "k3d", "k3d.role": role, "k3d.version": "v5.8.3"}
    if cluster:
        labels["k3d.cluster"] = cluster
    return labels


def net(nid, name, members, created=20_000, labels=None):
    """A user-defined network and its endpoints (the container ids on it that are running)."""
    return {"Id": nid, "Name": name, "Created": iso(created), "Labels": labels or {}, "Containers": {m: {} for m in members}}


def anon(name):
    return {"Type": "volume", "Name": name}


def anon_vol(name, created):
    return {"Name": name, "CreatedAt": iso(created), "Labels": {"com.docker.volume.anonymous": ""}}


Call = namedtuple("Call", "name args timeout left final")


class Traced:
    """A controlled monotonic clock and ONE ordered trace of everything the reaper spawns (docker, logger,
    journalctl: they all go through mod._exec). `cost(name, args, in_final_check)` is how many fake seconds a call
    takes; a call that costs more than its timeout is killed at its timeout (TimeoutExpired), like the real CLI.
    An `rm` that times out is still carried out by the fake dockerd (the CLI dying does not undo it)."""

    def __init__(self, mod, cost=None):
        self.t, self.trace, self.mod = 5000.0, [], mod
        self.cost = cost or (lambda name, args, final: 0.0)
        self.final = False
        self.start = self.t
        real, orig_final = mod._exec, mod.k3d_final_check
        mod.mono, mod.T0 = (lambda: self.t), self.t

        def final(*a, **kw):
            self.final = True
            try:
                return orig_final(*a, **kw)
            finally:
                self.final = False

        def ex(argv, timeout):
            name, args = os.path.basename(argv[0]), tuple(argv[1:])
            self.trace.append(Call(name, args, timeout, mod.time_left(), self.final))
            c = self.cost(name, args, self.final)
            if c > timeout:
                self.t += timeout
                if name == "docker" and args[:1] == ("rm",):
                    real(argv, 60)
                raise subprocess.TimeoutExpired(argv, timeout)
            self.t += c
            return real(argv, 60)
        mod.k3d_final_check, mod._exec = final, ex

    def labels(self):
        out = []
        for c in self.trace:
            a = c.args
            if c.name == "logger":
                out.append("log")
            elif c.name != "docker":
                out.append(c.name)
            elif a[:1] == ("ps",):
                out.append("ps:filter" if "--filter" in a else "ps")
            elif a[:2] == ("network", "inspect"):
                out.append("network inspect")
            else:
                out.append(a[0])
        return out

    def elapsed(self):
        return self.t - self.start


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.fx = Fx(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


class BoundaryTests(Base):
    def test_captured_line_offset_is_parsed(self):
        # a large receive lag makes the logrus time the earlier estimate, so the +03:00 offset decides B
        logged = datetime.datetime.fromisoformat("2026-10-12T13:56:15+03:00").timestamp()
        entry = self.fx.entry(0, msg=CAPTURED)
        entry["__MONOTONIC_TIMESTAMP"] = str(int((logged - BTIME + 3600) * 1e6))
        self.fx.journal([[entry]])
        self.fx.run()
        st = self.fx.state()
        self.assertEqual((st["b_task"], st["b_repo"]), ("434665", "cchifor/platform"))
        self.assertAlmostEqual(st["b_boot"], logged - BTIME - 5, places=3)

    def test_receive_lag_never_pushes_the_boundary_later(self):
        self.fx.journal([[self.fx.entry(49_990, mono_lag=30.0)]])
        self.fx.run()
        self.assertAlmostEqual(self.fx.state()["b_boot"], 49_990 - 5, places=3)

    def test_unanchored_line_is_ignored_and_filters_are_passed(self):
        self.fx.journal([[self.fx.entry(49_990, msg="x " + task_msg(49_990))]])
        self.fx.run()
        self.assertNotIn("b_boot", self.fx.state())
        args = self.fx.text("journalctl.args")
        for f in (f"_PID={MAINPID}", "_COMM=act_runner", f"_SYSTEMD_UNIT={SERVICE}"):
            self.assertIn(f, args)

    def test_no_task_line_uses_only_the_timeout_floor(self):
        self.fx.add_proc(P + 200, 1, 30_000)   # older than the floor (38_600)
        self.fx.add_proc(P + 201, 1, 45_000)   # 1.4h old: could belong to a live job
        self.fx.run(GITEA_REAP_MODE="enforce")
        self.assertEqual(sorted({p for _, p in self.fx.kills()}), [P + 200])

    def test_late_edge_falls_back_to_the_floor(self):
        self.fx.journal([[self.fx.entry(49_000)]])   # B is 1000s old at the first tick (a deploy, a reboot)
        self.fx.add_proc(P + 200, 1, 45_000)         # before B, after the floor: the late edge must not take it
        self.fx.run(GITEA_REAP_MODE="enforce")
        self.assertEqual(self.fx.kills(), [])
        self.assertIn("late-edge", self.fx.state()["last_pass"]["kind"])

    def test_refusals_capacity_comm_and_logged_once(self):
        (self.fx.root / "config.yaml").write_text("runner:\n  capacity: 2\n")
        self.fx.add_proc(P + 200, 1, 10)
        self.fx.run(GITEA_REAP_MODE="enforce")
        self.fx.run(GITEA_REAP_MODE="enforce", GITEA_REAP_NOW=str(NOW + 5))
        self.assertEqual(self.fx.kills(), [])
        self.assertEqual(self.fx.text("logger.log").count("refuse: act_runner capacity is not 1"), 1)
        self.assertIn("gitea_runner_reap_refused 1", self.fx.prom())
        (self.fx.root / "config.yaml").write_text("runner:\n  capacity: 1\n")
        (self.fx.proc / str(MAINPID) / "comm").write_text("bash\n")
        self.fx.run(GITEA_REAP_MODE="enforce", GITEA_REAP_NOW=str(NOW + 10))
        self.assertIn("not act_runner", self.fx.text("logger.log"))
        self.assertEqual(self.fx.kills(), [])

    def test_boundary_moving_mid_pass_is_recomputed(self):
        self.fx.journal([[self.fx.entry(49_985)], [self.fx.entry(49_990, cursor="s=1;i=49991")], []])
        self.fx.add_proc(P + 200, 1, 49_983)   # after the old B (49_980), before the new one (49_985)
        self.fx.run(GITEA_REAP_MODE="enforce")
        self.assertIn(P + 200, {p for _, p in self.fx.kills()})
        self.assertAlmostEqual(self.fx.state()["b_boot"], 49_990 - 5, places=3)

    def test_a_compound_job_timeout_sets_the_floor(self):
        # 4h30m (the role default since ailab#2301): floor = 50_000 - 16_200 - 600 = 33_200. The single-term
        # parser this replaced refused `4h30m`, which turned the whole reaper off.
        self.fx.add_proc(P + 200, 1, 33_000)   # older than the floor
        self.fx.add_proc(P + 201, 1, 34_000)   # 4.4h old: could belong to a live job
        self.fx.run(GITEA_REAP_MODE="enforce", GITEA_RUNNER_JOB_TIMEOUT="4h30m")
        self.assertEqual(sorted({p for _, p in self.fx.kills()}), [P + 200])
        self.assertIn("gitea_runner_reap_refused 0", self.fx.prom())

    def test_durations_the_reaper_and_act_runner_read_alike(self):
        mod, _env = self.fx.load()
        for s, n in (("3h", 10_800), ("4h30m", 16_200), ("270m", 16_200), ("16200s", 16_200), ("16200", 16_200),
                     ("1h0m30s", 3_630)):
            self.assertEqual(mod.parse_duration(s), n, s)
        for s in ("4.5h", "", "h", "4h 30m", "30ms", "-3h", "0", "0s", "0h", "0h0m0s", "7d1s", "169h", "99999999h"):
            with self.assertRaises(ValueError, msg=s):
                mod.parse_duration(s)
        self.assertEqual(mod.parse_duration("7d"), 604_800)    # the cap itself is allowed
        self.assertEqual(mod.parse_duration("168h"), 604_800)

    def test_an_unparsable_zero_or_absurd_job_timeout_refuses(self):
        # zero would make the floor 10 minutes (the grace alone), younger than a live job
        self.fx.add_proc(P + 200, 1, 10)
        for t in ("4.5h", "0", "0h", "8d"):
            with self.subTest(timeout=t):
                self.fx.run(GITEA_REAP_MODE="enforce", GITEA_RUNNER_JOB_TIMEOUT=t)
                self.assertEqual(self.fx.kills(), [])
                self.assertIn("gitea_runner_reap_refused 1", self.fx.prom())

    def test_dead_cursor_is_cleared(self):
        self.fx.journal([[self.fx.entry(49_990)], []])
        self.fx.run()
        self.assertIn("cursor", self.fx.state())
        (self.fx.root / "cursor.fail").write_text("")
        self.fx.run(GITEA_REAP_NOW=str(NOW + 5))
        self.assertNotIn("cursor", self.fx.state())


class ProcessTests(Base):
    def setUp(self):
        super().setUp()
        self.fx.journal([[self.fx.entry(49_990)]])      # B ~= 49_985, a fresh edge
        self.fx.add_proc(P + 101, MAINPID, 10)          # the live job's step: descendant
        self.fx.add_proc(P + 200, 1, 20_000)            # a leftover, re-parented
        self.fx.add_proc(P + 201, 1, 49_995)            # started after B: the job's own server
        self.fx.add_proc(P + 202, 1, 20_000, state="Z")
        self.fx.add_proc(P + 203, 99_999_999, 49_992)   # broken parent chain, after B

    def test_log_mode_reports_masked_and_signals_nothing(self):
        self.fx.run()
        self.assertEqual(self.fx.kills(), [])
        log = self.fx.text("logger.log")
        self.assertIn(f"would-reap process pid={P + 200}", log)
        self.assertNotIn("hunter2", log)
        for pid in (P + 101, P + 201, P + 202, P + 203):
            self.assertNotIn(f"pid={pid} ", log)

    def test_enforce_terms_then_kills_only_the_leftover(self):
        self.fx.run(GITEA_REAP_MODE="enforce")
        self.assertEqual(self.fx.kills(), [(15, P + 200), (9, P + 200)])

    def test_pid_reuse_between_snapshot_and_signal_is_skipped(self):
        mod, env = self.fx.load(GITEA_REAP_MODE="enforce")
        orig = mod.process_candidates

        def snapshot_then_reuse(mainpid, e_boot):
            out = orig(mainpid, e_boot)
            self.fx.add_proc(P + 200, 1, 49_999, in_cgroup=False)   # pid now names a NEW process
            return out
        mod.process_candidates = snapshot_then_reuse
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()
        self.assertEqual(self.fx.kills(), [])

    def test_no_real_signal_without_the_kill_indirection(self):
        with self.assertRaises(AssertionError):
            self.fx.run(GITEA_REAP_MODE="enforce", GITEA_REAP_KILL_CMD="")


class DockerTests(Base):
    def setUp(self):
        super().setUp()
        self.fx.journal([[self.fx.entry(49_990)]])

    def test_container_rules(self):
        self.fx.docker(containers=[
            ctr("c1", "old-leftover", 20_000, 20_000),
            ctr("c2", "restarted", 20_000, 49_995),
            ctr("c3", "new", 49_996, 49_996),
            ctr("c4", "buildx_buildkit_builder0", 100, 100, image="moby/buildkit:buildx-stable-1"),
            ctr("c5", "dsh-conductor-image-pin", 100, 100, labels={"io.dsh.conductor.image-pin": "0.1.0"}),
            ctr("c6", "kept-by-label", 100, 100, labels={"ci.keep": ""}),
            ctr("c7", "never-started", 20_000, None)])
        self.fx.run()
        w = "\n".join(self.fx.would())
        self.assertIn("container old-leftover", w)
        self.assertIn("container never-started", w)
        for n in ("restarted", " new ", "buildx", "image-pin", "kept-by-label"):
            self.assertNotIn(n, w)

    def test_pin_kept_by_the_host_var_regex_alone(self):
        self.fx.docker(containers=[ctr("c5", "dsh-conductor-image-pin", 100, 100, image="sha256:318b")])
        self.fx.run(GITEA_CLEANUP_INFRA_EXCLUDE_RE="buildkit|buildx| /dsh-conductor-image-pin$")
        self.assertEqual(self.fx.would(), [])

    def test_inspect_failure_fails_closed(self):
        self.fx.docker(containers=[ctr("c1", "live-db", 49_996, 49_996, mounts=[{"Type": "volume", "Name": "jobvol"}])],
                       volumes=[{"Name": "jobvol", "CreatedAt": iso(20_000), "Labels": {"com.docker.compose.project": "p"}}],
                       inspect_fail=True)
        self.fx.run()
        self.assertEqual(self.fx.would(), [])
        self.assertIn("gitea_runner_reap_docker_skipped 1", self.fx.prom())

    def test_network_without_its_reference_set_fails_closed(self):
        self.fx.docker(networks=[{"Id": "n1", "Name": "stale_default", "Created": iso(20_000),
                                  "Labels": {"com.docker.compose.project": "stale"}}])   # no Containers
        self.fx.run()
        self.assertEqual(self.fx.would(), [])
        self.assertIn("gitea_runner_reap_docker_skipped 1", self.fx.prom())

    def test_malformed_volume_or_container_record_fails_closed(self):
        for fx_kw in ({"volumes": [{"Name": "platform_x", "CreatedAt": 12345, "Labels": {"com.docker.compose.project": "p"}}]},
                      {"containers": [{"Id": "c1", "Name": "/x", "Created": iso(100), "State": {}, "Config": {}, "Mounts": [],
                                       "NetworkSettings": {"Networks": {}}}]}):
            with self.subTest(**{k: "malformed" for k in fx_kw}):
                (self.fx.root / "state.json").unlink(missing_ok=True)
                self.fx.docker(**fx_kw)
                self.fx.run()
                self.assertEqual(self.fx.would(), [])
                self.assertIn("gitea_runner_reap_docker_skipped 1", self.fx.prom())

    def test_volume_with_null_labels_is_valid_and_kept(self):
        self.fx.docker(volumes=[{"Name": "named_cache", "CreatedAt": iso(100), "Labels": None}])
        self.fx.run()
        self.assertEqual(self.fx.would(), [])
        self.assertIn("gitea_runner_reap_docker_skipped 0", self.fx.prom())

    def test_missing_timestamps_are_never_ancient(self):
        self.fx.docker(volumes=[{"Name": "noage", "CreatedAt": "", "Labels": {"com.docker.compose.project": "p"}}],
                       networks=[{"Id": "n9", "Name": "noage_net", "Created": "garbage", "Labels": {"com.docker.compose.project": "p"}, "Containers": {}}])
        self.fx.run()
        self.assertEqual(self.fx.would(), [])

    def test_project_veto_spares_a_project_the_current_job_runs(self):
        self.fx.docker(containers=[ctr("old", "hostexecutor-db-1", 20_000, 20_000, labels=compose("hostexecutor", "db")),
                                   ctr("new", "hostexecutor-web-1", 49_997, 49_997, labels=compose("hostexecutor", "web"))],
                       volumes=[{"Name": "hostexecutor_relay-db", "CreatedAt": iso(20_000), "Labels": {"com.docker.compose.project": "hostexecutor"}}])
        self.fx.run()
        self.assertEqual(self.fx.would(), [])

    def test_peer_hosts_attribute_containers_networks_and_volumes(self):
        self.fx.docker(
            containers=[ctr("a", "gitea-old", 100, 100, labels=compose("gproj", "db")),
                        ctr("b", "github-old", 100, 100, labels=compose("ghproj", "db", workdir="/home/runner/actions-runner/_work/x")),
                        ctr("d", "dotdot", 100, 100, labels=compose("dd", "db", workdir=WORKDIR + "/../../etc"))],
            volumes=[{"Name": "gproj_data", "CreatedAt": iso(100), "Labels": {"com.docker.compose.project": "gproj"}},
                     {"Name": "ghproj_data", "CreatedAt": iso(100), "Labels": {"com.docker.compose.project": "ghproj"}},
                     {"Name": "b" * 64, "CreatedAt": iso(100), "Labels": {"com.docker.volume.anonymous": ""}}],
            networks=[{"Id": "n1", "Name": "ghproj_default", "Created": iso(100), "Labels": {"com.docker.compose.project": "ghproj"}, "Containers": {}}])
        self.fx.run(GITEA_CLEANUP_PEER_SERVICES="actions.runner.cchifor-platform.service")
        w = "\n".join(self.fx.would())
        self.assertIn("gitea-old", w)
        self.assertIn("gproj_data", w)
        for n in ("github-old", "dotdot", "ghproj_data", "ghproj_default", "b" * 64):
            self.assertNotIn(n, w)

    def test_volume_and_network_reference_rules(self):
        self.fx.docker(
            containers=[ctr("live", "live-job-db", 49_996, 49_996, mounts=[{"Type": "volume", "Name": "kept_used"}], networks=["usednet"]),
                        ctr("old", "old-db", 20_000, 20_000, mounts=[{"Type": "volume", "Name": "via_candidate"}])],
            volumes=[{"Name": "platform_pgdata", "CreatedAt": iso(20_000), "Labels": {"com.docker.compose.project": "platform"}},
                     {"Name": "a" * 64, "CreatedAt": iso(20_000), "Labels": {"com.docker.volume.anonymous": ""}},
                     {"Name": "named_cache", "CreatedAt": iso(20_000), "Labels": {}},
                     {"Name": "kept_used", "CreatedAt": iso(20_000), "Labels": {"com.docker.compose.project": "x"}},
                     {"Name": "via_candidate", "CreatedAt": iso(20_000), "Labels": {"com.docker.compose.project": "y"}},
                     {"Name": "new_vol", "CreatedAt": iso(49_998), "Labels": {"com.docker.compose.project": "z"}},
                     {"Name": "keep_vol", "CreatedAt": iso(20_000), "Labels": {"com.docker.compose.project": "w", "ci.keep": ""}}],
            networks=[{"Id": "n1", "Name": "stale_default", "Created": iso(20_000), "Labels": {"com.docker.compose.project": "stale"}, "Containers": {}},
                      {"Id": "n2", "Name": "usednet", "Created": iso(20_000), "Labels": {"com.docker.compose.project": "u"}, "Containers": {"live": {}}},
                      {"Id": "n3", "Name": "bridge", "Created": iso(10), "Labels": {}, "Containers": {}}])
        self.fx.run()
        w = "\n".join(self.fx.would())
        for n in ("platform_pgdata", "a" * 64, "via_candidate", "stale_default"):
            self.assertIn(n, w)
        for n in ("named_cache", "kept_used", "new_vol", "keep_vol", "usednet", "bridge"):
            self.assertNotIn(n, w)

    def test_enforce_removes_and_log_never_does(self):
        self.fx.docker(containers=[ctr("c1", "old-leftover", 20_000, 20_000)],
                       volumes=[{"Name": "platform_x", "CreatedAt": iso(20_000), "Labels": {"com.docker.compose.project": "platform"}}])
        self.fx.run()
        removals = [l for l in self.fx.text("docker.log").splitlines() if l.startswith(("rm ", "network rm ", "volume rm "))]
        self.assertEqual(removals, [])
        (self.fx.root / "state.json").unlink()
        self.fx.run(GITEA_REAP_MODE="enforce")
        log = self.fx.text("docker.log")
        self.assertIn("rm -f c1", log)
        self.assertIn("volume rm platform_x", log)
        self.assertGreaterEqual(log.count("ps -aq --no-trunc"), 2, "enforce takes a second snapshot before removing")


class K3dTests(Base):
    """ailab#2301: a cancelled job's k3d registry (k3d-relay-e2e-reg-185358) stayed Up on ci-runner-6. In log
    mode the reaper removes k3d leftovers anyway, as whole units, with their anonymous volumes."""

    def setUp(self):
        super().setUp()
        self.fx.journal([[self.fx.entry(49_990)]])      # B ~= 49_985, a fresh edge; floor 38_600

    def removals(self):
        return [l for l in self.fx.text("docker.log").splitlines() if l.startswith(("rm ", "network rm ", "volume rm "))]

    def test_log_mode_removes_a_leftover_registry_with_its_anonymous_volume(self):
        self.fx.docker(
            containers=[ctr("r1", "k3d-relay-e2e-reg-185358", 49_000, 49_000, image="registry:2.8.3", labels=k3d(),
                            mounts=[anon("a" * 64)], networks=["relay-e2e-185358"]),
                        ctr("x1", "old-leftover", 20_000, 20_000, mounts=[anon("b" * 64)])],
            volumes=[anon_vol("a" * 64, 49_000), anon_vol("b" * 64, 20_000)],
            networks=[{"Id": "n1", "Name": "relay-e2e-185358", "Created": iso(49_000), "Labels": {}, "Containers": {"r1": {}}}])
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v r1"])
        self.assertIn("reap k3d leftover container k3d-relay-e2e-reg-185358 (registry:2.8.3) of k3d container "
                      "k3d-relay-e2e-reg-185358", self.fx.text("logger.log"))
        w = "\n".join(self.fx.would())
        self.assertIn("container old-leftover", w)           # everything else is still only reported
        self.assertIn("volume " + "b" * 64, w)
        self.assertNotIn("k3d-relay", w)
        self.assertNotIn("a" * 64, w)                         # went with its container (rm -v)
        self.assertIn('gitea_runner_reap_last_reaped{kind="container"} 1', self.fx.prom())
        self.assertGreaterEqual(self.fx.text("docker.log").count("ps -aq --no-trunc"), 2,
                                "a second snapshot must agree before a k3d leftover is removed")
        self.assertNotIn("r1", [w["id"] for w in self.fx.state().get("would", [])])

    def test_a_whole_leftover_cluster_goes_in_one_call(self):
        c = "relay-e2e185358"
        self.fx.docker(containers=[ctr(i, f"k3d-{c}-{n}", 48_000, 48_100, labels=k3d(c, r), networks=["relay-e2e-185358"])
                                   for i, n, r in (("s0", "server-0", "server"), ("a0", "agent-0", "agent"),
                                                   ("lb", "serverlb", "loadbalancer"), ("t0", "tools", "noRole"))],
                       networks=[net("n1", "relay-e2e-185358", ["s0", "a0", "lb", "t0"])])
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v a0 lb s0 t0"])
        self.assertIn("ps -aq --no-trunc --filter label=k3d.cluster=relay-e2e185358", self.fx.text("docker.log"))

    def test_a_cluster_and_the_registry_on_its_network_go_together(self):
        # relay's layout: `--registry-use` puts the registry on the cluster's network, so each is an endpoint
        # on the other's network; checked and removed as one group
        self.fx.docker(containers=[ctr("s0", "k3d-c-server-0", 30_000, 30_000, labels=k3d("c", "server"), networks=["k3d-c"]),
                                   ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d(), networks=["k3d-c", "bridge"])],
                       networks=[net("n1", "k3d-c", ["s0", "r1"])])
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v r1 s0"])

    def test_a_change_after_the_second_snapshot_removes_nothing(self):
        # the change lands after the second snapshot (its last call is `volume ls`) and before the rm
        c = "relay-e2e185358"
        members = [ctr("s0", f"k3d-{c}-server-0", 30_000, 30_000, labels=k3d(c, "server"), networks=["k3d-c"]),
                   ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d(), networks=["k3d-c"])]
        nets = [net("n1", "k3d-c", ["s0", "r1"])]
        restarted = ctr("r1", "k3d-reg", 30_000, 49_998, labels=k3d(), networks=["k3d-c"], restarts=1)
        joined = ctr("j1", "job-web", 49_998, 49_998, networks=["k3d-c"])
        node = ctr("a1", f"k3d-{c}-agent-1", 49_998, None, labels=k3d(c, "agent"))   # created, not started
        for name, change in (
                ("a member restarted", {"containers": [members[0], restarted]}),
                ("a member restarted, same StartedAt shape, RestartCount moved",
                 {"containers": [members[0], dict(members[1], RestartCount=1)]}),
                ("a container attached to the network", {"containers": members + [joined],
                                                         "networks": [net("n1", "k3d-c", ["s0", "r1", "j1"])]}),
                ("a node joined the cluster", {"containers": members + [node]}),
                ("the network went away", {"networks": []})):
            with self.subTest(change=name):
                for f in ("state.json", "docker.log", "logger.log", "then.calls"):
                    (self.fx.root / f).unlink(missing_ok=True)
                self.fx.docker(containers=members, networks=nets, then={"after": ["volume", "ls"], "n": 2, "set": change})
                self.fx.run()
                self.assertEqual(self.removals(), [])
                self.assertIn("k3d leftover k3d cluster relay-e2e185358 + k3d container k3d-reg kept:",
                              self.fx.text("logger.log"))
        # the control: the same fixture with no change goes
        for f in ("state.json", "docker.log", "logger.log", "then.calls"):
            (self.fx.root / f).unlink(missing_ok=True)
        self.fx.docker(containers=members, networks=nets)
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v r1 s0"])

    def test_a_change_seen_by_the_last_inspect_of_the_final_check_removes_nothing(self):
        # the change lands right BEFORE the final check's last read (its `inspect` of the members): the third
        # `network inspect` is the final check's, after the two snapshots' (a unit with a network)
        c = "late"
        members = [ctr("s0", f"k3d-{c}-server-0", 30_000, 30_000, labels=k3d(c, "server"), networks=["k3d-l"]),
                   ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d(), networks=["k3d-l"])]
        self.fx.docker(containers=members, networks=[net("n1", "k3d-l", ["s0", "r1"])],
                       then={"after": ["network", "inspect"], "n": 3,
                             "set": {"containers": [members[0], ctr("r1", "k3d-reg", 30_000, 49_998, labels=k3d(),
                                                                    networks=["k3d-l"], restarts=1)]}})
        self.fx.run()
        self.assertEqual(self.removals(), [])
        self.assertIn('last_k3d_kept{reason="restarted"} 2', self.fx.prom())   # the cluster and the registry

    def test_an_endpoint_the_container_inventory_missed_keeps_the_unit(self):
        # the network inventory is read after the container inventory: a container that joined in between is
        # only an endpoint, and its id is unknown
        mod, _env = self.fx.load()
        reg = mod.container_view(ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d(), networks=["e2e"]))
        cand, left = mod.k3d_select([reg], [net("n1", "e2e", ["r1", "j-unknown"])], [reg])
        self.assertEqual((cand, left), ([], {}))
        cand, left = mod.k3d_select([reg], [net("n1", "e2e", ["r1"])], [reg])
        self.assertEqual(left, {("container", "k3d-reg"): ("r1",)})

    def test_a_cluster_the_current_job_extended_or_restarted_is_kept_whole(self):
        c = "shared"
        for young in (ctr("a1", f"k3d-{c}-agent-1", 49_995, 49_995, labels=k3d(c, "agent")),     # k3d node create
                      ctr("a1", f"k3d-{c}-agent-1", 48_000, 49_996, labels=k3d(c, "agent")),     # k3d cluster start
                      ctr("a1", f"k3d-{c}-agent-1", 48_000, 48_000, labels=dict(k3d(c, "agent"), **{"ci.keep": ""}))):
            with self.subTest(young=young["Created"] + young["State"]["StartedAt"] + str(young["Config"]["Labels"])):
                (self.fx.root / "state.json").unlink(missing_ok=True)
                (self.fx.root / "docker.log").unlink(missing_ok=True)
                (self.fx.root / "logger.log").unlink(missing_ok=True)
                self.fx.docker(containers=[ctr("s0", f"k3d-{c}-server-0", 48_000, 48_000, labels=k3d(c, "server")), young])
                self.fx.run()
                self.assertEqual(self.removals(), [])
                self.assertEqual([l for l in self.fx.would() if "k3d-" in l], [], "a kept unit is not a would-reap either")

    def test_a_registry_on_a_live_containers_network_is_kept(self):
        self.fx.docker(containers=[ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d(), networks=["e2e"]),
                                   ctr("j1", "job-web", 49_996, 49_996, networks=["e2e"])])
        self.fx.run()
        self.assertEqual(self.removals(), [])

    def test_the_default_bridge_is_not_a_shared_network(self):
        self.fx.docker(containers=[ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d(), networks=["bridge"]),
                                   ctr("j1", "job-web", 49_996, 49_996, networks=["bridge"])])
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v r1"])

    def test_a_kept_unit_keeps_what_shares_a_network_with_it(self):
        # the live job's container is on n2 only; the old cluster spans n1 and n2; the old registry is on n1 only
        self.fx.docker(containers=[ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d(), networks=["n1"]),
                                   ctr("s0", "k3d-c-server-0", 30_000, 30_000, labels=k3d("c", "server"), networks=["n1", "n2"]),
                                   ctr("j1", "job-web", 49_996, 49_996, networks=["n2"])])
        self.fx.run()
        self.assertEqual(self.removals(), [])

    def test_a_unit_kept_for_one_member_keeps_its_neighbours(self):
        # the live job added agent-1 (no network of its own here); the cluster's old server shares n1 with an
        # old registry, which the live cluster may be using (`--registry-use`)
        self.fx.docker(containers=[ctr("s0", "k3d-c-server-0", 30_000, 30_000, labels=k3d("c", "server"), networks=["n1"]),
                                   ctr("a1", "k3d-c-agent-1", 49_996, 49_996, labels=k3d("c", "agent")),
                                   ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d(), networks=["n1"])])
        self.fx.run()
        self.assertEqual(self.removals(), [])

    def test_only_what_k3d_made_label_and_name(self):
        self.fx.docker(containers=[ctr("n1", "k3d-lookalike", 20_000, 20_000),
                                   ctr("n2", "registry", 20_000, 20_000, labels=k3d())])
        self.fx.run()
        self.assertEqual(self.removals(), [])
        w = "\n".join(self.fx.would())
        self.assertIn("container k3d-lookalike", w)     # a k3d- name without the label: an ordinary container
        self.assertNotIn("container registry", w)       # the label alone: k3d's, not removable (no k3d- name) and
                                                        # not the generic path's either

    def test_the_switch_off_leaves_k3d_to_the_mode(self):
        self.fx.docker(containers=[ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d())])
        self.fx.run(GITEA_REAP_K3D_ORPHANS="0")
        self.assertEqual(self.removals(), [])
        self.assertIn("container k3d-reg", "\n".join(self.fx.would()))

    def test_the_reaper_kill_switch_stops_k3d_too(self):
        self.fx.docker(containers=[ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d())])
        self.fx.run(GITEA_REAP_MODE="off")
        self.assertEqual(self.fx.text("docker.log"), "")

    def test_a_late_edge_takes_only_what_is_older_than_the_floor(self):
        self.fx.journal([[self.fx.entry(49_000)]])   # B is 1000 s old: the floor (38_600) decides
        self.fx.docker(containers=[ctr("r1", "k3d-before-b", 45_000, 45_000, labels=k3d()),
                                   ctr("r2", "k3d-before-floor", 30_000, 30_000, labels=k3d())])
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v r2"])

    def test_with_no_task_line_the_periodic_pass_uses_the_floor(self):
        self.fx.journal([[]])
        self.fx.docker(containers=[ctr("r1", "k3d-young", 45_000, 45_000, labels=k3d()),
                                   ctr("r2", "k3d-old", 30_000, 30_000, labels=k3d())])
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v r2"])

    def test_a_second_snapshot_that_disagrees_removes_nothing(self):
        c = "grows"
        first = [ctr("s0", f"k3d-{c}-server-0", 30_000, 30_000, labels=k3d(c, "server"))]
        self.fx.docker(containers=first)
        mod, env = self.fx.load()
        orig = mod.docker_snapshot

        def then_a_node_joins():
            out = orig()
            self.fx.docker(containers=first + [ctr("a1", f"k3d-{c}-agent-1", 49_997, 49_997, labels=k3d(c, "agent"))])
            return out
        mod.docker_snapshot = then_a_node_joins
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()
        self.assertEqual(self.removals(), [])

    def test_enforce_a_member_vanishing_between_snapshots_leaves_the_survivor_to_nobody(self):
        # enforce: s0 and a0 are a leftover cluster in the first snapshot; a0 is gone in the second, so the
        # unit's members differ and the unit is not removed. s0 is still an ordinary-looking candidate in
        # both snapshots, but it is a k3d member: the generic path must not take it, and when it is
        # restarted after the second snapshot (adopted by a job) nothing may remove it.
        c = "vanish"
        s0 = ctr("s0", f"k3d-{c}-server-0", 30_000, 30_000, labels=k3d(c, "server"), mounts=[anon("a" * 64)])
        a0 = ctr("a0", f"k3d-{c}-agent-0", 30_000, 30_000, labels=k3d(c, "agent"))
        self.fx.docker(containers=[s0, a0], volumes=[anon_vol("a" * 64, 30_000)])
        mod, env = self.fx.load(GITEA_REAP_MODE="enforce")
        orig, calls = mod.docker_snapshot, []

        def changing():
            out = orig()
            calls.append(1)
            if len(calls) == 1:      # between the snapshots a0 disappears
                self.fx.docker(containers=[s0], volumes=[anon_vol("a" * 64, 30_000)])
            elif len(calls) == 2:    # after the second one s0 is restarted by a job
                self.fx.docker(containers=[dict(s0, State={"StartedAt": iso(49_998)}, RestartCount=1)])
            return out
        mod.docker_snapshot = changing
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.removals(), [], "no generic removal of a k3d member, no volume removal either")
        self.assertIn('gitea_runner_reap_last_k3d_kept{reason="snapshot_mismatch"} 1', self.fx.prom())

    def half(self, **kw):
        c = "half"
        self.fx.docker(containers=[ctr(i, f"k3d-{c}-{n}", 30_000, 30_000, labels=k3d(c, r), networks=["k3d-half"],
                                       mounts=[anon("v" * 63 + i[0])])
                                   for i, n, r in (("s0", "server-0", "server"), ("a0", "agent-0", "agent"),
                                                   ("lb", "serverlb", "loadbalancer"))],
                       volumes=[anon_vol("v" * 63 + i[0], 30_000) for i in ("s0", "a0", "lb")],
                       networks=[net("n1", "k3d-half", ["s0", "a0", "lb"])], **kw)

    def test_a_failed_rm_is_found_by_the_relist_and_the_rest_are_counted(self):
        for mode in ("log", "enforce"):
            with self.subTest(mode=mode):
                for f in ("state.json", "docker.log", "logger.log"):
                    (self.fx.root / f).unlink(missing_ok=True)
                self.half(rm_fail=["a0"])
                self.fx.run(GITEA_REAP_MODE=mode)
                # ONE call for the whole unit; a0 (still there) is never taken by a second call or the generic path
                self.assertEqual(self.removals(), ["rm -f -v a0 lb s0"])
                log = self.fx.text("logger.log")
                failed = [l for l in log.splitlines() if l.startswith("reap k3d leftover") and "FAILED" in l]
                self.assertEqual(len(failed), 1)
                self.assertIn("k3d-half-agent-0", failed[0])
                self.assertIn("a0", failed[0])
                self.assertEqual(len([l for l in log.splitlines() if l.startswith("reap k3d leftover")]), 3)
                self.assertIn('gitea_runner_reap_last_reaped{kind="container"} 2', self.fx.prom())

    def test_a_timed_out_or_failing_rm_that_removed_everything_counts_everything(self):
        # the call's exit status says nothing: dockerd finished the removals, or the CLI was killed first
        self.half(rm_exit_all=True)
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v a0 lb s0"])
        self.assertNotIn("FAILED", self.fx.text("logger.log"))
        self.assertIn('gitea_runner_reap_last_reaped{kind="container"} 3', self.fx.prom())
        # the CLI killed by its timeout: run() returns None (the same as a non-zero exit) after dockerd is done
        (self.fx.root / "state.json").unlink()
        (self.fx.root / "logger.log").unlink()
        self.half()
        mod, env = self.fx.load()
        real, timeouts = mod.run, []

        tr = Traced(mod)
        real_ex = mod._exec

        def ex(argv, timeout):
            if argv[1] == "rm":
                timeouts.append(timeout)
                real_ex(argv, timeout)
                raise subprocess.TimeoutExpired(argv, timeout)
            return real_ex(argv, timeout)
        mod._exec = ex
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()
        self.assertNotIn("FAILED", self.fx.text("logger.log"))
        self.assertIn('gitea_runner_reap_last_reaped{kind="container"} 3', self.fx.prom())
        self.assertEqual(len(timeouts), 1)
        self.assertTrue(5 <= timeouts[0] <= 45, timeouts)

    def test_a_cli_killed_while_dockerd_still_removes_counts_only_what_is_gone(self):
        # the rm times out with a0 still being removed: the re-list still shows it, so it is FAILED and not
        # counted; it is not retried by a second rm in this tick; by the next tick dockerd is done, and nothing
        # is removed twice
        self.half(rm_slow=["a0"])
        mod, env = self.fx.load()
        tr = Traced(mod, cost=lambda name, args, final: 99 if args[:1] == ("rm",) else 0.0)
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()
        self.assertEqual(self.removals(), ["rm -f -v a0 lb s0"])
        self.assertEqual(tr.labels().count("rm"), 1)
        failed = [l for l in self.fx.text("logger.log").splitlines() if "FAILED" in l]
        self.assertEqual(len(failed), 1)
        self.assertIn("k3d-half-agent-0", failed[0])
        self.assertIn('gitea_runner_reap_last_reaped{kind="container"} 2', self.fx.prom())
        rm_call = [c for c in tr.trace if c.args[:1] == ("rm",)][0]
        self.assertTrue(5 <= rm_call.timeout <= 45, rm_call.timeout)
        (self.fx.root / "state.json").unlink()
        (self.fx.root / "logger.log").unlink()
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v a0 lb s0"], "nothing is removed twice")
        self.assertNotIn("FAILED", self.fx.text("logger.log"))
        self.assertIn('gitea_runner_reap_last_reaped{kind="container"} 0', self.fx.prom())

    def test_a_failed_relist_counts_nothing_and_says_so(self):
        self.half(ps_fail_after_rm=True)
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v a0 lb s0"])
        log = self.fx.text("logger.log")
        self.assertIn("removal outcome unknown", log)
        self.assertNotIn("reap k3d leftover container", log)
        self.assertIn('gitea_runner_reap_last_reaped{kind="container"} 0', self.fx.prom())

    def run_traced(self, tr_cost=None, **over):
        mod, env = self.fx.load(**over)
        tr = Traced(mod, cost=tr_cost)
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()
        return mod, tr

    def test_nothing_runs_between_the_last_final_check_read_and_the_rm(self):
        # the exact order of every external call of a removed cluster: ... ps(filter) -> network inspect ->
        # inspect -> rm -> ps, with NO logger or other call between the last read and the rm, and exactly one
        # unfiltered full-id listing after it
        self.half()
        mod, tr = self.run_traced()
        seq = tr.labels()
        self.assertEqual(seq.count("rm"), 1)
        i = seq.index("rm")
        self.assertEqual(seq[i - 3:i + 2], ["ps:filter", "network inspect", "inspect", "rm", "ps"], seq)
        after = [c for c in tr.trace[i + 1:] if c.name == "docker"]
        self.assertEqual([c.args for c in after], [("ps", "-aq", "--no-trunc")], "ONE unfiltered listing after the rm")
        self.assertEqual(tr.trace[i].args, ("rm", "-f", "-v", "a0", "lb", "s0"))
        self.assertEqual(seq[i + 2:], ["log"] * 3 + seq[i + 2 + 3:])   # the per-container log lines come after it
        # every call's timeout stays within what was left of the pass when it started (a log line may use the
        # 5 s grace past the deadline), the final check's within the part kept for the rm and the re-list
        for c in tr.trace:
            self.assertLessEqual(c.timeout, c.left + (mod.LOG_GRACE_SEC if c.name == "logger" else 0) + 1e-6, c)
            if c.final:
                self.assertLessEqual(c.timeout, c.left - mod.FINAL_RESERVE_SEC + 1e-6, c)
        self.assertLessEqual(tr.trace[i].timeout, tr.trace[i].left - mod.K3D_RELIST_SEC + 1e-6)
        self.assertLessEqual(tr.trace[i + 1].timeout, mod.K3D_RELIST_SEC)

    def test_a_slow_final_check_is_refused_and_state_and_beacon_are_still_written(self):
        # each read of the final check takes 9.9 s of a 35 s pass: the third has only 5.2 s of its share left,
        # is cut, and the unit is kept (deadline): no rm, and the run still writes its state and beacon
        self.half()
        mod, tr = self.run_traced(lambda name, args, final: 9.9 if final else 0.0, GITEA_REAP_DEADLINE_SEC="35")
        self.assertNotIn("rm", tr.labels())
        self.assertEqual(self.removals(), [])
        self.assertIn('last_k3d_kept{reason="deadline"} 1', self.fx.prom())
        self.assertIn("gitea_runner_reap_last_run_seconds", self.fx.prom())
        self.assertIn("last_pass", self.fx.state())
        final_calls = [c for c in tr.trace if c.final]
        self.assertEqual(len(final_calls), 3)
        for c in final_calls:
            self.assertLessEqual(c.timeout, c.left - mod.FINAL_RESERVE_SEC + 1e-6, c)
        self.assertLessEqual(tr.elapsed(), 35 + mod.LOG_GRACE_SEC)

    def test_a_slow_logger_cannot_push_the_pass_past_its_deadline(self):
        # twelve registries, each unit ending in a log line that takes as long as it is allowed: the pass
        # still stops starting units at 20 s left, logs the skipped ones in ONE line, and finishes by 55 s
        self.fx.docker(containers=[ctr(f"r{n:02d}", f"k3d-reg-{n:02d}", 30_000, 30_000, labels=k3d()) for n in range(12)])
        mod, tr = self.run_traced(lambda name, args, final: 99 if name == "logger" else 0.0)
        self.assertEqual(len(self.removals()), 11)
        self.assertIn('last_k3d_kept{reason="deadline"} 1', self.fx.prom())
        self.assertIn("gitea_runner_reap_last_run_seconds", self.fx.prom())
        self.assertIn("last_pass", self.fx.state())
        self.assertLessEqual(tr.elapsed(), mod.DEADLINE_SEC + mod.LOG_GRACE_SEC + 1e-6)
        for c in tr.trace:
            if c.name == "logger":
                self.assertLessEqual(c.timeout, mod.LOG_TIMEOUT_SEC)
        self.assertEqual(len([c for c in tr.trace if c.name == "logger" and "lack of time" in c.args[-1]]), 1)

    def test_units_skipped_for_lack_of_time_are_logged_in_one_line(self):
        self.fx.docker(containers=[ctr(f"r{n}", f"k3d-reg-{n}", 30_000, 30_000, labels=k3d()) for n in range(3)])
        self.spend(35)
        self.assertEqual(self.removals(), [])
        lines = [l for l in self.fx.text("logger.log").splitlines() if "lack of time" in l]
        self.assertEqual(len(lines), 1)
        for n in range(3):
            self.assertIn(f"k3d container k3d-reg-{n}", lines[0])
        self.assertIn('last_k3d_kept{reason="deadline"} 3', self.fx.prom())

    def test_a_refused_call_is_a_failed_call_never_a_removal(self):
        # with the pass out of time every docker call is refused (nothing is spawned), so no inventory, no
        # removal; the journal and logger are refused too, and the run still ends normally
        self.half()
        mod, env = self.fx.load()
        mod.T0 -= 60
        spawned = []
        mod._exec = lambda argv, timeout: spawned.append(argv) or self.fail("a call was spawned past the deadline")
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()
        self.assertEqual(spawned, [])
        self.assertIn("gitea_runner_reap_last_run_seconds", self.fx.prom())

    def cluster_of(self, n):
        c = "big"
        return [ctr(f"m{i:02d}", f"k3d-{c}-agent-{i}", 30_000, 30_000, labels=k3d(c, "agent")) for i in range(n)]

    def test_a_group_of_fifty_goes_in_one_call_and_fifty_one_is_kept(self):
        self.fx.docker(containers=self.cluster_of(50))
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v " + " ".join(f"m{i:02d}" for i in range(50))])
        self.assertIn('gitea_runner_reap_last_reaped{kind="container"} 50', self.fx.prom())
        for mode in ("log", "enforce"):
            with self.subTest(mode=mode):
                for f in ("state.json", "docker.log", "logger.log"):
                    (self.fx.root / f).unlink(missing_ok=True)
                self.fx.docker(containers=self.cluster_of(51))
                self.fx.run(GITEA_REAP_MODE=mode)
                self.assertEqual(self.removals(), [], "never removed in pieces, nor by the generic path")
                self.assertIn('last_k3d_kept{reason="too_large"} 1', self.fx.prom())
                self.assertIn("kept: 51 containers is more than the 50", self.fx.text("logger.log"))

    def spend(self, seconds, after_snapshot=2, **over):
        """Run with `seconds` of the pass's deadline used up once the n-th snapshot is taken (T0 moves back)."""
        mod, env = self.fx.load(**over)
        orig, calls = mod.docker_snapshot, []

        def snap():
            out = orig()
            calls.append(1)
            if len(calls) == after_snapshot:
                mod.T0 -= seconds
            return out
        mod.docker_snapshot = snap
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()

    def test_a_unit_is_not_started_without_time_for_its_final_check_and_rm(self):
        self.half()
        self.spend(35)    # 15 s left of 50: under K3D_UNIT_MIN_SEC
        self.assertEqual(self.removals(), [])
        self.assertIn('last_k3d_kept{reason="deadline"} 1', self.fx.prom())
        self.assertIn("kept for lack of time (1;", self.fx.text("logger.log"))
        self.assertIn("gitea_runner_reap_last_run_seconds", self.fx.prom())      # beacon still written
        self.assertIn("last_pass", self.fx.state())                              # state still written

    def test_a_final_check_that_used_the_time_leaves_the_unit_unremoved(self):
        self.half()
        mod, env = self.fx.load()
        orig = mod.k3d_final_check

        def slow(*a, **kw):
            out = orig(*a, **kw)
            mod.T0 -= 42      # the check passed, with 8 s left: 3 s for the rm after the re-list reserve
            return out
        mod.k3d_final_check = slow
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()
        self.assertEqual(self.removals(), [])
        self.assertIn('last_k3d_kept{reason="deadline"} 1', self.fx.prom())

    def test_the_rm_is_capped_by_what_is_left_of_the_deadline(self):
        self.half()
        mod, env = self.fx.load()
        real, timeouts = mod.run, []

        def spy(argv, timeout=15, **kw):
            if argv[1] == "rm":
                timeouts.append(min(timeout, mod.time_left() - kw.get("reserve", 0)))
            return real(argv, timeout=timeout, **kw)
        mod.run = spy
        orig, calls = mod.docker_snapshot, []

        def snap():
            out = orig()
            calls.append(1)
            if len(calls) == 2:
                mod.T0 -= 27      # 23 s left: the unit starts, the rm gets about 18 s (left - 5 s for the re-list)
            return out
        mod.docker_snapshot = snap
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError):
            mod.main()
        self.assertEqual(self.removals(), ["rm -f -v a0 lb s0"])
        self.assertEqual(len(timeouts), 1)
        self.assertTrue(12 < timeouts[0] <= 18.5, timeouts)

    def test_the_generic_removals_stop_at_the_same_deadline(self):
        self.fx.docker(containers=[ctr("x1", "old-leftover", 20_000, 20_000)],
                       volumes=[{"Name": "platform_x", "CreatedAt": iso(20_000), "Labels": {"com.docker.compose.project": "platform"}}])
        self.spend(60, GITEA_REAP_MODE="enforce")
        self.assertEqual(self.removals(), [])
        self.assertIn("gitea_runner_reap_last_run_seconds", self.fx.prom())
        self.assertIn("last_pass", self.fx.state())

    def test_enforce_leaves_a_renamed_k3d_container_and_its_volume_alone(self):
        # `docker rename` after k3d made it: the label stays, the name no longer says k3d- (so it is no unit)
        self.fx.docker(containers=[ctr("h1", "held-agent", 30_000, 30_000, labels=k3d("held", "agent"),
                                       mounts=[anon("c" * 64)]),
                                   ctr("h2", "held-registry", 30_000, 30_000, labels={"app": "k3d"},
                                       mounts=[anon("d" * 64)]),
                                   ctr("h3", "held-cluster-only", 30_000, 30_000, labels={"k3d.cluster": "x"},
                                       mounts=[anon("e" * 64)]),
                                   ctr("x1", "old-leftover", 20_000, 20_000)],
                       volumes=[anon_vol(ch * 64, 30_000) for ch in "cde"])
        self.fx.run(GITEA_REAP_MODE="enforce")
        self.assertEqual(self.removals(), ["rm -f x1"], "no generic removal of a renamed k3d container or its volume")

    def test_a_half_removed_unit_is_judged_afresh_next_tick(self):
        # a0 survived the timeout; the next tick finds it alone, old, and takes it ...
        c = "half"
        a0 = ctr("a0", f"k3d-{c}-agent-0", 30_000, 30_000, labels=k3d(c, "agent"), networks=["k3d-half"])
        self.fx.docker(containers=[a0], networks=[net("n1", "k3d-half", ["a0"])])
        self.fx.run()
        self.assertEqual(self.removals(), ["rm -f -v a0"])
        # ... but not if a stale endpoint of something unknown is still on its network (kept, and visible)
        (self.fx.root / "docker.log").unlink()
        (self.fx.root / "state.json").unlink(missing_ok=True)
        self.fx.docker(containers=[a0], networks=[net("n1", "k3d-half", ["a0", "ghost"])])
        self.fx.run()
        self.assertEqual(self.removals(), [])
        self.assertIn('gitea_runner_reap_last_k3d_kept{reason="in_use"} 1', self.fx.prom())

    def test_an_incomplete_inventory_removes_nothing(self):
        self.fx.docker(containers=[ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d())], inspect_fail=True)
        self.fx.run()
        self.assertEqual(self.removals(), [])
        self.assertIn("gitea_runner_reap_docker_skipped 1", self.fx.prom())

    def test_enforce_takes_k3d_with_its_volumes_and_the_rest_as_before(self):
        self.fx.docker(containers=[ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d(), mounts=[anon("a" * 64)]),
                                   ctr("x1", "old-leftover", 20_000, 20_000)],
                       volumes=[anon_vol("a" * 64, 30_000),
                                {"Name": "platform_x", "CreatedAt": iso(20_000), "Labels": {"com.docker.compose.project": "platform"}}])
        self.fx.run(GITEA_REAP_MODE="enforce")
        self.assertEqual(self.removals(), ["rm -f -v r1", "rm -f x1", "volume rm platform_x"])


class ClockStepTests(Base):
    """Docker timestamps are wall-clock: a step between taking the boundary and removing anything means the
    boundary cannot be trusted, so nothing is removed and no process signalled that tick."""

    def setUp(self):
        super().setUp()
        self.fx.journal([[self.fx.entry(49_990)]])
        self.fx.add_proc(P + 200, 1, 10)
        self.fx.docker(containers=[ctr("r1", "k3d-reg", 30_000, 30_000, labels=k3d()),
                                   ctr("x1", "old-leftover", 20_000, 20_000)])

    def run_with_step(self, step, **over):
        mod, env = self.fx.load(**over)
        real, calls = mod.time.time, []

        def stepped():
            calls.append(1)
            return real() + (0 if len(calls) == 1 else step)   # the first read is the boundary's
        with mock.patch.dict(os.environ, env), mock.patch("os.kill", side_effect=AssertionError), \
                mock.patch.object(mod.time, "time", stepped):
            mod.main()

    def removals(self):
        return [l for l in self.fx.text("docker.log").splitlines() if l.startswith(("rm ", "network rm ", "volume rm "))]

    def test_a_backward_step_removes_nothing(self):
        for mode in ("log", "enforce"):
            with self.subTest(mode=mode):
                for f in ("state.json", "docker.log", "logger.log", "kill.log"):
                    (self.fx.root / f).unlink(missing_ok=True)
                self.run_with_step(-30, GITEA_REAP_MODE=mode)
                self.assertEqual(self.removals(), [])
                self.assertEqual(self.fx.kills(), [])
                self.assertIn("wall clock stepped -30.0s since the boundary was taken", self.fx.text("logger.log"))
                self.assertIn("gitea_runner_reap_docker_skipped 1", self.fx.prom())

    def test_a_forward_step_removes_nothing(self):
        self.run_with_step(+30, GITEA_REAP_MODE="enforce")
        self.assertEqual((self.removals(), self.fx.kills()), ([], []))

    def test_a_steady_clock_removes_as_before(self):
        self.run_with_step(+1, GITEA_REAP_MODE="enforce")   # within the 2 s tolerance
        self.assertEqual(self.removals(), ["rm -f -v r1", "rm -f x1"])
        self.assertNotEqual(self.fx.kills(), [])


class AdoptionAndBeaconTests(Base):
    def tick(self, dt, **kw):
        self.fx.run(GITEA_REAP_NOW=str(NOW + dt), **kw)

    def test_network_join_by_a_newer_container_is_adoption(self):
        self.fx.journal([[self.fx.entry(49_990)], []])
        net = {"Id": "n1", "Name": "stale_default", "Created": iso(20_000), "Labels": {"com.docker.compose.project": "stale"}, "Containers": {}}
        self.fx.docker(networks=[net])
        self.fx.run()
        self.fx.docker(containers=[ctr("j", "job-web", 50_040, 50_040, networks=["stale_default"])],
                       networks=[dict(net, Containers={"j": {}})])
        self.tick(60)
        self.assertIn("ADOPTED would-reap network stale_default", self.fx.text("logger.log"))
        self.assertIn("gitea_runner_reap_adopted_48h 1", self.fx.prom())

    def test_same_project_different_service_is_not_adoption(self):
        self.fx.journal([[self.fx.entry(49_990)], []])
        self.fx.docker(containers=[ctr("old", "hostexecutor-relay-db-1", 20_000, 20_000, labels=compose("hostexecutor", "relay-db"))])
        self.fx.run()
        self.fx.docker(containers=[ctr("old", "hostexecutor-relay-db-1", 20_000, 20_000, labels=compose("hostexecutor", "relay-db")),
                                   ctr("new", "hostexecutor-web-1", 50_040, 50_040, labels=compose("hostexecutor", "web"))])
        self.tick(60)
        self.assertNotIn("ADOPTED", self.fx.text("logger.log"))

    def test_same_project_and_service_is_adoption(self):
        self.fx.journal([[self.fx.entry(49_990)], []])
        self.fx.docker(containers=[ctr("old", "p-db-1", 20_000, 20_000, labels=compose("p", "db"))])
        self.fx.run()
        self.fx.docker(containers=[ctr("old", "p-db-1", 20_000, 20_000, labels=compose("p", "db")),
                                   ctr("new", "p-db-2", 50_040, 50_040, labels=compose("p", "db"))])
        self.tick(60)
        self.assertIn("ADOPTED would-reap container p-db-1", self.fx.text("logger.log"))

    def test_process_burning_cpu_after_being_reported_is_adoption(self):
        self.fx.journal([[self.fx.entry(49_990)], []])
        self.fx.add_proc(P + 200, 1, 20_000, cpu=50)
        self.fx.run()
        self.fx.add_proc(P + 200, 1, 20_000, cpu=50 + 300, in_cgroup=False)
        self.tick(60)
        self.assertIn(f"ADOPTED would-reap process pid {P + 200}", self.fx.text("logger.log"))

    def test_beacon_keeps_the_last_pass_counts_between_passes(self):
        self.fx.journal([[self.fx.entry(49_990)], []])
        self.fx.add_proc(P + 200, 1, 20_000)
        self.fx.run()
        self.tick(5)   # no edge, no periodic: a plain tick
        prom = self.fx.prom()
        self.assertIn('gitea_runner_reap_last_candidates{kind="process"} 1', prom)
        self.assertIn("gitea_runner_reap_boundary_age_seconds 20\n", prom)   # B = 49_990 - 5, now + 5
        self.assertIn("gitea_runner_reap_mode 1", prom)

    def test_kill_switch_publishes_mode_zero_and_does_nothing(self):
        self.fx.add_proc(P + 200, 1, 10)
        self.fx.run(GITEA_REAP_MODE="off")
        self.assertIn("gitea_runner_reap_mode 0", self.fx.prom())
        self.assertEqual(self.fx.text("journalctl.args"), "")
        self.assertEqual(self.fx.kills(), [])

    def test_missing_boundary_reports_minus_one(self):
        self.fx.run()
        self.assertIn("gitea_runner_reap_boundary_age_seconds -1", self.fx.prom())


class EnvDriftTests(unittest.TestCase):
    # tunables that deliberately stay at their script defaults (no role var)
    SCRIPT_DEFAULT_ONLY = {"GITEA_REAP_PROBE_SEC", "GITEA_REAP_TERM_WAIT_SEC", "GITEA_REAP_EDGE_MAX_LAG_SEC",
                           "GITEA_REAP_DEADLINE_SEC", "GITEA_REAP_ADOPT_CPU_TICKS"}

    def test_every_tunable_the_reaper_reads_is_rendered_in_the_env_file(self):
        keys = set(re.findall(r'\bcfg\("([A-Z_]+)"', SCRIPT.read_text())) - self.SCRIPT_DEFAULT_ONLY
        rendered = set(re.findall(r"^([A-Z_]+)=", ENV_TEMPLATE.read_text(), re.M))
        self.assertEqual(sorted(keys - rendered), [], "reaper tunables missing from gitea-runner-reclaim.env.j2")

    def test_script_defaults_equal_the_role_defaults(self):
        # Every case above sets the job timeout explicitly, so a drifted script default would be tested by
        # nothing. The floor is the reaper's own "no job is still running" rule: it must use the timeout
        # act_runner enforces.
        defaults = (HERE.parent / "defaults" / "main.yml").read_text()
        src = SCRIPT.read_text()
        for var, knob, conv in (("gitea_runner_job_timeout", "GITEA_RUNNER_JOB_TIMEOUT", str),
                                ("gitea_runner_reap_k3d_orphans", "GITEA_REAP_K3D_ORPHANS",
                                 lambda v: {"true": "1", "false": "0"}[v.lower()])):
            with self.subTest(var=var):
                role = re.findall(rf"^{var}:\s*(\S+)", defaults, re.M)
                self.assertEqual(len(role), 1, f"{var} must be defined once in defaults/main.yml")
                script = re.findall(rf'cfg\("{knob}", "([^"]*)"\)', src)
                self.assertEqual(script, [conv(role[0])], f"{knob} script default vs {var}")

    def test_injection_points_never_come_from_the_env_file(self):
        src = SCRIPT.read_text()
        for name in ("GITEA_REAP_NOW", "GITEA_REAP_KILL_CMD", "GITEA_REAP_PROC_ROOT", "GITEA_REAP_DOCKER"):
            self.assertIn(f'inj("{name}"', src)
            self.assertNotIn(f'cfg("{name}"', src)


if __name__ == "__main__":
    unittest.main(verbosity=1)
