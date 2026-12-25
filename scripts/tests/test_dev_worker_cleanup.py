"""Tests for the dev-worker `cleanup` tool (ansible/roles/dev_worker/files/cleanup).

The tool's contract, pinned here:
  * It removes exactly what its plan lists, and the plan is a pure function of docker state.
  * A stack is only "stale" when NOTHING in it was created or started within --stale-days, or
    when its compose working directory is gone. A stack someone touched recently is kept.
  * Stopped containers of a stack that still has running containers are kept (they are the
    live stack's one-shot jobs).
  * An image is only removable when no container that SURVIVES the plan uses it.
  * Only anonymous, unattached volumes go by default; named stack volumes only with the stack
    and only when the stack is orphaned or --volumes is set.
  * Tool caches are opt-in (--caches): emptying them under a running install breaks it.
  * Without --y it needs an interactive yes; a non-interactive run without --y removes nothing.
"""
import importlib.machinery
import io
import json
import importlib.util
import pathlib
import unittest
from datetime import datetime, timedelta, timezone

_PATH = pathlib.Path(__file__).resolve().parents[2] / "ansible/roles/dev_worker/files/cleanup"
_loader = importlib.machinery.SourceFileLoader("dw_cleanup", str(_PATH))
_spec = importlib.util.spec_from_loader("dw_cleanup", _loader)
cl = importlib.util.module_from_spec(_spec)
_loader.exec_module(cl)  # must not touch docker at import time

NOW = datetime(2026, 9, 23, 18, 0, tzinfo=timezone.utc)


def ago(**kw):
    return NOW - timedelta(**kw)


def ctr(cid, *, project=None, workdir=None, running=False, created, started=None, finished=None,
        image="img-a", mounts=(), restarts=0):
    labels = {}
    if project:
        labels["com.docker.compose.project"] = project
        labels["com.docker.compose.project.working_dir"] = workdir or f"/ws/{project}"
    return cl.Container(
        id=cid, name=f"n-{cid}", image_id=image, labels=labels, running=running,
        created=created, started=started or created, finished=finished, mounts=tuple(mounts),
        restart_count=restarts,
    )


def img(iid, *, created, size=1_000_000_000, tags=("repo:tag",)):
    return cl.Image(id=iid, tags=tuple(tags), created=created, size=size)


def vol(name, *, project=None, size=100):
    labels = {"com.docker.compose.project": project} if project else {}
    return cl.Volume(name=name, labels=labels, size=size)


ANON = "a" * 64


class PlanTest(unittest.TestCase):
    def plan(self, containers=(), images=(), vols=(), existing_dirs=None, boot_times=(), **opts):
        o = cl.Options(**{**dict(stale_days=14, stopped_hours=24, image_days=7, cache_keep_gb=10,
                                 keep_stacks=False, volumes=False, caches=False), **opts})
        dirs = existing_dirs if existing_dirs is not None else {c.labels.get(
            "com.docker.compose.project.working_dir") for c in containers} - {None}
        return cl.build_plan(list(containers), list(images), list(vols), build_cache_bytes=0,
                             tool_caches=[], opts=o, now=NOW, dir_exists=lambda p: p in dirs,
                             boot_times=boot_times)

    def ids(self, plan, kind):
        return sorted(i for a in plan if a.kind == kind for i in a.ids)

    def test_old_stack_is_stale_recent_stack_is_kept(self):
        cs = [ctr("old1", project="old", running=True, created=ago(days=35)),
              ctr("new1", project="wip", running=True, created=ago(days=8))]
        p = self.plan(cs)
        self.assertEqual(self.ids(p, "stack"), ["old1"])

    def test_one_recent_start_keeps_the_whole_stack(self):
        cs = [ctr("s1", project="p", running=True, created=ago(days=30)),
              ctr("s2", project="p", running=True, created=ago(days=30), started=ago(hours=2))]
        self.assertEqual(self.ids(self.plan(cs), "stack"), [])

    def test_orphaned_stack_goes_at_any_age_with_its_volumes(self):
        cs = [ctr("o1", project="gone", running=True, created=ago(hours=1),
                  mounts=["gone_pgdata"])]
        vs = [vol("gone_pgdata", project="gone")]
        p = self.plan(cs, vols=vs, existing_dirs=set())
        self.assertEqual(self.ids(p, "stack"), ["o1"])
        self.assertEqual(self.ids(p, "volume"), ["gone_pgdata"])

    def test_stale_stack_keeps_named_volumes_unless_asked(self):
        cs = [ctr("x1", project="old", created=ago(days=40), mounts=["old_db"])]
        vs = [vol("old_db", project="old")]
        self.assertEqual(self.ids(self.plan(cs, vols=vs), "volume"), [])
        self.assertEqual(self.ids(self.plan(cs, vols=vs, volumes=True), "volume"), ["old_db"])

    def test_restart_at_boot_is_not_activity(self):
        # A 5-week-old stack whose containers the daemon restarted at boot 10 hours ago.
        boot = ago(hours=10)
        cs = [ctr("b1", project="old", running=True, created=ago(days=35),
                  started=boot + timedelta(minutes=2))]
        self.assertEqual(self.ids(self.plan(cs, boot_times=[boot]), "stack"), ["b1"])
        # Docker can stamp the boot-time start slightly BEFORE now-minus-uptime (clock stepped
        # at boot), which must still count as the boot restart (seen live on dev-worker-3).
        cs0 = [ctr("b0", project="old", running=True, created=ago(days=35),
                   started=boot - timedelta(seconds=40))]
        self.assertEqual(self.ids(self.plan(cs0, boot_times=[boot]), "stack"), ["b0"])
        # ...but a start well after boot is someone using it.
        cs2 = [ctr("b2", project="used", running=True, created=ago(days=35),
                   started=boot + timedelta(hours=3))]
        self.assertEqual(self.ids(self.plan(cs2, boot_times=[boot]), "stack"), [])

    def test_restart_at_an_earlier_boot_is_not_activity_either(self):
        # dev-worker-3: stopped workers still carry the StartedAt of the 2026-09-11 reboot.
        earlier, current = ago(days=12), ago(hours=10)
        cs = [ctr("w1", project="old", created=ago(days=35), started=earlier + timedelta(minutes=2)),
              ctr("w2", project="old", running=True, created=ago(days=35), started=current)]
        self.assertEqual(self.ids(self.plan(cs, boot_times=[current]), "stack"), [])
        self.assertEqual(self.ids(self.plan(cs, boot_times=[current, earlier]), "stack"),
                         ["w1", "w2"])

    def test_crash_loop_restart_is_not_activity(self):
        # dev-worker-4: platform-a7-airlock-1, 2137 policy restarts in 3 weeks, "started" 10 s ago.
        cs = [ctr("loop", project="a7", running=True, created=ago(days=22),
                  started=ago(seconds=10), restarts=2137),
              ctr("seed", project="a7", created=ago(days=22), finished=ago(days=22))]
        self.assertEqual(self.ids(self.plan(cs), "stack"), ["loop", "seed"])

    def test_fully_stopped_recent_stack_is_kept_whole(self):
        # review (#847): `compose stop` on WIP two days ago must not lose its containers after
        # --stopped-hours; only the 14-day stack rule may remove a stack's containers.
        cs = [ctr("s1", project="wip", created=ago(days=3), finished=ago(days=2)),
              ctr("s2", project="wip", created=ago(days=3), finished=ago(days=2))]
        p = self.plan(cs)
        self.assertEqual(self.ids(p, "container"), [])
        self.assertEqual(self.ids(p, "stack"), [])

    def test_recent_exit_is_activity_but_not_a_shutdown_or_crash_loop(self):
        # review (#847): a long job that exited an hour ago is in use...
        cs = [ctr("job", project="batch", created=ago(days=30), started=ago(days=30),
                  finished=ago(hours=1))]
        self.assertEqual(self.ids(self.plan(cs), "stack"), [])
        # ...but a stop caused by a reboot (finish right before a boot) is not,
        boot = ago(hours=10)
        cs2 = [ctr("r", project="old", created=ago(days=30), finished=boot - timedelta(seconds=20))]
        self.assertEqual(self.ids(self.plan(cs2, boot_times=[boot]), "stack"), ["r"])
        # ...and neither is a crash-loop exit.
        cs3 = [ctr("c", project="loop", created=ago(days=30), finished=ago(minutes=1), restarts=40)]
        self.assertEqual(self.ids(self.plan(cs3), "stack"), ["c"])

    def test_keep_stacks_disables_stack_removal(self):
        cs = [ctr("old1", project="old", running=True, created=ago(days=35))]
        self.assertEqual(self.ids(self.plan(cs, keep_stacks=True), "stack"), [])

    def test_stopped_containers_of_a_live_stack_are_kept(self):
        cs = [ctr("web", project="live", running=True, created=ago(days=3)),
              ctr("migrate", project="live", created=ago(days=3), finished=ago(days=3)),
              ctr("lone", created=ago(days=5), finished=ago(days=5)),
              ctr("fresh", created=ago(hours=2), finished=ago(hours=1))]
        self.assertEqual(self.ids(self.plan(cs), "container"), ["lone"])

    def test_image_used_by_a_surviving_container_is_kept(self):
        cs = [ctr("old1", project="old", running=True, created=ago(days=35), image="img-old"),
              ctr("keep", project="wip", running=True, created=ago(days=1), image="img-keep")]
        ims = [img("img-old", created=ago(days=40)), img("img-keep", created=ago(days=40)),
               img("img-unused", created=ago(days=10)), img("img-young", created=ago(days=2))]
        self.assertEqual(self.ids(self.plan(cs, ims), "image"), ["img-old", "img-unused"])

    def test_image_removal_targets_every_tag(self):
        # `docker rmi <id>` refuses an image with several tags ("referenced in multiple
        # repositories", seen live on dev-worker-3); removing every tag deletes it without -f.
        ims = [img("sha256:multi", created=ago(days=30), tags=("postgres:16", "mirror/postgres:16")),
               img("sha256:bare", created=ago(days=30), tags=())]
        p = self.plan([], ims)
        cmds = {a.ids[0]: a.command for a in p if a.kind == "image"}
        self.assertEqual(cmds["sha256:multi"], ["docker", "rmi", "postgres:16", "mirror/postgres:16"])
        self.assertEqual(cmds["sha256:bare"], ["docker", "rmi", "sha256:bare"])

    def test_only_anonymous_unattached_volumes_by_default(self):
        cs = [ctr("c", created=ago(hours=1), running=True, mounts=["b" * 64])]
        vs = [vol(ANON), vol("b" * 64), vol("named_thing"), vol("c" * 64, project="p")]
        self.assertEqual(self.ids(self.plan(cs, vols=vs), "volume"), [ANON])

    def test_tool_caches_are_opt_in(self):
        o = cl.Options(stale_days=14, stopped_hours=24, image_days=7, cache_keep_gb=10,
                       keep_stacks=False, volumes=False, caches=False)
        tc = [cl.CacheItem(name="npm cache", path="/h/.npm/_cacache", size=5, command=["true"])]
        p = cl.build_plan([], [], [], build_cache_bytes=0, tool_caches=tc, opts=o, now=NOW,
                          dir_exists=lambda p: True)
        self.assertEqual([a for a in p if a.kind == "cache"], [])
        o2 = cl.Options(**{**o.__dict__, "caches": True})
        p2 = cl.build_plan([], [], [], build_cache_bytes=0, tool_caches=tc, opts=o2, now=NOW,
                           dir_exists=lambda p: True)
        self.assertEqual([a.label for a in p2 if a.kind == "cache"], ["npm cache"])

    def test_build_cache_keeps_the_newest_n_gb(self):
        # `buildx prune --filter until=` removes NOTHING on buildx 0.37 / BuildKit 0.33 (the old
        # weekly timer logged "Total: 0B" while 20 GB sat unused), so cleanup caps the cache by
        # size instead: keep the most recently used N GB, estimate only the excess.
        o = cl.Options(stale_days=14, stopped_hours=24, image_days=7, cache_keep_gb=10,
                       keep_stacks=False, volumes=False, caches=False)
        p = cl.build_plan([], [], [], build_cache_bytes=25 * 10**9, tool_caches=[], opts=o,
                          now=NOW, dir_exists=lambda p: True)
        (a,) = p
        self.assertEqual(a.size, 15 * 10**9)
        self.assertEqual(a.command, ["docker", "buildx", "prune", "-f", "--max-used-space", "10GB"])
        under = cl.build_plan([], [], [], build_cache_bytes=9 * 10**9, tool_caches=[], opts=o,
                              now=NOW, dir_exists=lambda p: True)
        self.assertEqual(under, [])

    def test_uv_prune_size_is_not_counted_as_freed(self):
        o = cl.Options(stale_days=14, stopped_hours=24, image_days=7, cache_keep_gb=10,
                       keep_stacks=False, volumes=False, caches=True)
        tc = [cl.CacheItem(name="uv cache (prune unused)", path="/h/.cache/uv", size=7 * 10**9,
                           command=["uv", "cache", "prune"], exact=False)]
        (a,) = cl.build_plan([], [], [], build_cache_bytes=0, tool_caches=tc, opts=o, now=NOW,
                             dir_exists=lambda p: True)
        self.assertIsNone(a.size)
        self.assertIn("7.0 GB", a.detail)

    def test_build_cache_row_only_when_reclaimable(self):
        o = cl.Options(stale_days=14, stopped_hours=24, image_days=7, cache_keep_gb=10,
                       keep_stacks=False, volumes=False, caches=False)
        empty = cl.build_plan([], [], [], build_cache_bytes=0, tool_caches=[], opts=o, now=NOW,
                              dir_exists=lambda p: True)
        some = cl.build_plan([], [], [], build_cache_bytes=11 * 10**9, tool_caches=[], opts=o, now=NOW,
                             dir_exists=lambda p: True)
        self.assertEqual([a.kind for a in empty], [])
        self.assertEqual([a.kind for a in some], ["buildcache"])


class DisplayTest(unittest.TestCase):
    def test_grouping_keeps_the_plan_exact_but_the_table_short(self):
        plan = ([cl.Action("container", f"s-{i}", "stackA", "2d", None, [f"c{i}"]) for i in range(5)]
                + [cl.Action("volume", "v" * 40, "anonymous", "", 10, [f"{i:064x}"]) for i in range(4)]
                + [cl.Action("image", f"img{i}", "id", "9d", 100 * i, [f"i{i}"]) for i in range(15)])
        rows = cl.display_rows(plan, show_all=False)
        cats = [r[0] for r in rows]
        self.assertEqual(cats.count("Stopped container"), 1)
        self.assertIn("5 stopped containers", rows[cats.index("Stopped container")][2])
        self.assertEqual(cats.count("Unused volume"), 1)
        self.assertEqual(cats.count("Unused image"), 11)         # 10 largest + "N more"
        more = [r for r in rows if "more images" in r[1]]
        self.assertEqual(len(more), 1)
        self.assertIn("5 more", more[0][1])                      # the 5 smallest roll up
        self.assertEqual(more[0][4], cl.fmt_size(sum(100 * i for i in range(5))))
        self.assertEqual(len(cl.display_rows(plan, show_all=True)), 5 + 4 + 15)


class ExecuteTest(unittest.TestCase):
    def run_exec(self, plan, fresh=None, stack_now=None, tag_ids=None):
        calls = []
        orig_fp, orig_tag = cl.live_stack_fingerprint, cl.tag_image_id
        cl.live_stack_fingerprint = lambda label: (stack_now or {}).get(label, frozenset())
        cl.tag_image_id = lambda tag: (tag_ids or {}).get(tag)

        class R:
            returncode, stdout, stderr = 0, "", ""

        orig = cl.sh
        cl.sh = lambda args, check=True: (calls.append(list(args)), R())[1]
        try:
            failures, skipped = cl.execute(plan, fresh_plan=fresh if fresh is not None else plan)
        finally:
            cl.sh = orig
            cl.live_stack_fingerprint, cl.tag_image_id = orig_fp, orig_tag
        return calls, failures, skipped

    def test_container_removal_leaves_volumes_to_the_volume_actions(self):
        # review (#847): `docker rm -v` deleted anonymous volumes that were ALSO planned as volume
        # actions, so the later `volume rm` failed and the run exited 1.
        plan = [cl.Action("stack", "old", "", "", None, ["c1"], fingerprint=frozenset({("c1", None, None)})),
                cl.Action("container", "lone", "", "", None, ["c2"]),
                cl.Action("volume", "v", "anonymous", "", 1, ["v" * 64])]
        calls, failures, _ = self.run_exec(plan, stack_now={"old": frozenset({("c1", None, None)})})
        rms = [c for c in calls if c[:2] == ["docker", "rm"]]
        self.assertTrue(rms)
        self.assertTrue(all("-v" not in c for c in rms), rms)
        self.assertIn(["docker", "rm", "c2"], rms)              # stopped: no force
        self.assertIn(["docker", "volume", "rm", "v" * 64], calls)
        self.assertEqual(failures, 0)

    def test_items_that_changed_since_the_scan_are_skipped(self):
        # review (#847): something started while the prompt was open must not be force-removed.
        fp = frozenset({("c1", None, None)})
        plan = [cl.Action("stack", "old", "", "", None, ["c1"], fingerprint=fp),
                cl.Action("container", "lone", "", "", None, ["c2"])]
        fresh = [cl.Action("stack", "old", "", "", None, ["c1"], fingerprint=fp)]  # c2 started
        calls, _, skipped = self.run_exec(plan, fresh, stack_now={"old": fp})
        self.assertEqual(skipped, 1)
        self.assertFalse(any("c2" in c for c in calls))


class ExecuteRound2Test(ExecuteTest):
    def test_stack_touched_during_execution_is_skipped(self):
        # review round 2 (#847): re-check each stack right before `rm -f`, not only at the rescan.
        fp = frozenset({("c1", ago(days=30), None)})
        plan = [cl.Action("stack", "old", "", "", None, ["c1"], fingerprint=fp)]
        restarted = frozenset({("c1", ago(seconds=5), None)})
        calls, _, skipped = self.run_exec(plan, stack_now={"old": restarted})
        self.assertEqual(skipped, 1)
        self.assertFalse(any(c[:3] == ["docker", "rm", "-f"] for c in calls))

    def test_image_tags_are_re_resolved_before_removal(self):
        # review round 2 (#847): a tag moved to a new image since the scan must not be removed.
        plan = [cl.Action("image", "app:1", "x", "9d", 1, ["sha256:old"],
                          ["docker", "rmi", "app:1", "app:latest"])]
        calls, _, _ = self.run_exec(plan, tag_ids={"app:1": "sha256:old", "app:latest": "sha256:new"})
        self.assertIn(["docker", "rmi", "app:1"], calls)
        calls, _, _ = self.run_exec(plan, tag_ids={"app:1": "sha256:new", "app:latest": "sha256:new"})
        self.assertIn(["docker", "rmi", "sha256:old"], calls)    # no tag left: remove by ID
        self.assertFalse(any("app:1" in c or "app:latest" in c for c in calls))


class FakeDocker:
    """`sh` stand-in for the loaders and execute(): answers by the docker subcommand."""

    def __init__(self, containers=(), images=(), rmi=None, present=(),
                 inspect_err="Error: No such image: sha256:gone"):
        self.containers, self.images = list(containers), list(images)
        self.rmi, self.present, self.calls = rmi, set(present), []
        self.inspect_err = inspect_err

    def __call__(self, args, check=True):
        args = list(args)
        self.calls.append(args)

        class R:
            returncode, stdout, stderr = 0, "", ""
        r = R()
        if args[:3] == ["docker", "ps", "-aq"]:
            r.stdout = "\n".join(str(d.get("Id")) for d in self.containers)
        elif args[:2] == ["docker", "inspect"]:
            r.stdout = json.dumps(self.containers)
        elif args[:4] == ["docker", "image", "ls", "-aq"]:
            r.stdout = "\n".join(str(d.get("Id")) for d in self.images)
        elif args[:3] == ["docker", "image", "inspect"]:
            if args[3:] and args[3] in self.present:
                r.stdout = "[{}]"
            elif len(args) == 4 and not self.images:
                r.returncode, r.stderr = 1, self.inspect_err
            else:
                r.stdout = json.dumps(self.images)
        elif args[:3] == ["docker", "system", "df"]:
            r.returncode = 1
        elif args[:2] == ["docker", "rmi"] and self.rmi:
            r.returncode, r.stderr = 1, self.rmi
        return r


OPTS = cl.Options(stale_days=14, stopped_hours=24, image_days=7, cache_keep_gb=10,
                  keep_stacks=False, volumes=False, caches=False)


class OddInspectEntryTest(unittest.TestCase):
    """dev-worker-3, 2026-10-22..26: docker 29 leaves `Created` out for an image with no config
    (strive/pin-manifest, 2 KB), and the KeyError aborted every disk-guard docker step for four
    days while /workspace filled to 92%. One odd entry must never stop the step."""

    def load(self, fn, fake):
        with mock.patch.object(cl, "sh", fake):
            return fn()

    def test_image_without_created_uses_its_last_tag_time(self):
        fake = FakeDocker(images=[
            {"Id": "sha256:art", "RepoTags": ["reg/pin-manifest:sha-1"], "Size": 2364,
             "Metadata": {"LastTagTime": "2026-10-22T11:01:00.123456789Z"}},
            {"Id": "sha256:ok", "RepoTags": ["app:1"], "Created": "2026-09-01T00:00:00Z", "Size": 5}])
        ims = {i.id: i for i in self.load(cl.load_images, fake)}
        self.assertEqual(ims["sha256:art"].created, datetime(2026, 10, 22, 11, 1, 0, 123456,
                                                             tzinfo=timezone.utc))
        self.assertEqual(ims["sha256:ok"].created, datetime(2026, 9, 1, tzinfo=timezone.utc))

    def test_image_of_unknown_age_is_kept_by_the_age_rule(self):
        fake = FakeDocker(images=[{"Id": "sha256:art", "RepoTags": ["reg/pin-manifest:sha-1"]}])
        ims = self.load(cl.load_images, fake)
        self.assertEqual([i.id for i in ims], ["sha256:art"])
        p = cl.build_plan([], ims, [], build_cache_bytes=0, tool_caches=[], opts=OPTS,
                          now=datetime.now(timezone.utc), dir_exists=lambda p: False)
        self.assertFalse([a for a in p if a.kind == "image"])

    def test_zero_last_tag_time_is_unknown_and_kept(self):
        # reviewer-claude (#1422): docker writes 0001-01-01 for a never-tagged image; that must
        # read as unknown (kept), not as year 1 (ancient, removable).
        fake = FakeDocker(images=[{"Id": "sha256:art", "RepoTags": [],
                                   "Metadata": {"LastTagTime": "0001-01-01T00:00:00Z"}}])
        before = datetime.now(timezone.utc)
        ims = self.load(cl.load_images, fake)
        self.assertGreaterEqual(ims[0].created, before)
        p = cl.build_plan([], ims, [], build_cache_bytes=0, tool_caches=[], opts=OPTS,
                          now=datetime.now(timezone.utc), dir_exists=lambda p: False)
        self.assertFalse([a for a in p if a.kind == "image"])

    def test_reproducible_image_loaded_recently_is_kept(self):
        # dev-worker-2 (2026-12-22): a reproducible build (SOURCE_DATE_EPOCH=0) is Created in
        # 1970; loaded into kind and used by no docker container, the age rule removed its tag
        # mid-run twice. Its age is when it was last tagged here, not when it says it was built.
        now = datetime.now(timezone.utc)
        fake = FakeDocker(images=[{"Id": "sha256:repro", "RepoTags": ["localhost/sandbox-test-host:abc"],
                                   "Created": "1970-01-01T00:00:00Z", "Size": 9,
                                   "Metadata": {"LastTagTime": (now - timedelta(hours=1)).isoformat()}}])
        ims = self.load(cl.load_images, fake)
        self.assertGreater(ims[0].created, now - timedelta(hours=2))
        p = cl.build_plan([], ims, [], build_cache_bytes=0, tool_caches=[], opts=OPTS,
                          now=now, dir_exists=lambda p: False)
        self.assertFalse([a for a in p if a.kind == "image"])

    def test_epoch_created_with_zero_tag_time_is_unknown_and_kept(self):
        # Docker emits Go's zero time when it has no tag time: that is unknown, not year 1.
        fake = FakeDocker(images=[{"Id": "sha256:repro", "RepoTags": ["localhost/x:1"],
                                   "Created": "1970-01-01T00:00:00Z",
                                   "Metadata": {"LastTagTime": "0001-01-01T00:00:00Z"}}])
        ims = self.load(cl.load_images, fake)
        self.assertGreater(ims[0].created, NOW)

    def test_normal_created_with_zero_tag_time_is_judged_by_created(self):
        fake = FakeDocker(images=[{"Id": "sha256:a", "RepoTags": ["app:1"],
                                   "Created": "2026-09-01T00:00:00Z",
                                   "Metadata": {"LastTagTime": "0001-01-01T00:00:00Z"}}])
        ims = self.load(cl.load_images, fake)
        self.assertEqual(ims[0].created, datetime(2026, 9, 1, tzinfo=timezone.utc))

    def test_go_formatted_tag_time_with_nanoseconds_and_offset_parses(self):
        fake = FakeDocker(images=[{"Id": "sha256:a", "RepoTags": ["app:1"],
                                   "Created": "1970-01-01T00:00:00Z",
                                   "Metadata": {"LastTagTime": "2026-12-22T20:10:53.123456789+01:00"}}])
        ims = self.load(cl.load_images, fake)
        self.assertEqual(ims[0].created, datetime(2026, 12, 22, 19, 10, 53, 123456, tzinfo=timezone.utc))

    def test_epoch_created_without_tag_time_is_unknown_and_kept(self):
        # A pre-2000 Created is a reproducible-build stamp, not an age: with no tag time either,
        # the age is unknown, and unknown is kept.
        fake = FakeDocker(images=[{"Id": "sha256:repro", "RepoTags": ["localhost/x:1"],
                                   "Created": "1970-01-01T00:00:00Z"}])
        before = datetime.now(timezone.utc)
        ims = self.load(cl.load_images, fake)
        self.assertGreaterEqual(ims[0].created, before)

    def test_image_age_is_the_later_of_build_and_tag(self):
        # An old build retagged here recently is young; a recent build tagged long ago is judged
        # by its build. Either way the later time wins.
        fake = FakeDocker(images=[
            {"Id": "sha256:retag", "RepoTags": ["app:2"], "Created": "2026-08-01T00:00:00Z",
             "Metadata": {"LastTagTime": "2026-09-20T00:00:00Z"}},
            {"Id": "sha256:built", "RepoTags": ["app:3"], "Created": "2026-09-21T00:00:00Z",
             "Metadata": {"LastTagTime": "2026-09-01T00:00:00Z"}}])
        ims = {i.id: i for i in self.load(cl.load_images, fake)}
        self.assertEqual(ims["sha256:retag"].created, datetime(2026, 9, 20, tzinfo=timezone.utc))
        self.assertEqual(ims["sha256:built"].created, datetime(2026, 9, 21, tzinfo=timezone.utc))
        p = cl.build_plan([], list(ims.values()), [], build_cache_bytes=0, tool_caches=[],
                          opts=OPTS, now=NOW, dir_exists=lambda p: False)
        self.assertFalse([a for a in p if a.kind == "image"])

    def test_old_image_with_old_tag_is_still_removed(self):
        # The fix must not keep everything: built and last tagged well past --image-days.
        fake = FakeDocker(images=[{"Id": "sha256:old", "RepoTags": ["app:0"],
                                   "Created": "2026-08-01T00:00:00Z",
                                   "Metadata": {"LastTagTime": "2026-08-02T00:00:00Z"}}])
        ims = self.load(cl.load_images, fake)
        p = cl.build_plan([], ims, [], build_cache_bytes=0, tool_caches=[], opts=OPTS,
                          now=NOW, dir_exists=lambda p: False)
        self.assertEqual([a.kind for a in p if a.kind == "image"], ["image"])

    def test_unparseable_image_entry_is_left_out_and_the_rest_load(self):
        fake = FakeDocker(images=[{"RepoTags": ["no-id:1"]},
                                  {"Id": "sha256:ok", "Created": "2026-09-01T00:00:00Z"}])
        with mock.patch("sys.stderr"):
            ims = self.load(cl.load_images, fake)
        self.assertEqual([i.id for i in ims], ["sha256:ok"])

    def test_container_without_created_loads_and_a_broken_one_is_pinned(self):
        fake = FakeDocker(containers=[
            {"Id": "c-nocreated", "Name": "/a", "Image": "sha256:i1",
             "State": {"Running": False, "FinishedAt": "2026-09-01T00:00:00Z"}},
            {"Id": "c-broken", "Image": "sha256:i2", "Mounts": [{"Type": "volume"}]}])
        with mock.patch("sys.stderr"):
            cs = {c.id: c for c in self.load(cl.load_containers, fake)}
        self.assertFalse(cs["c-nocreated"].running)
        self.assertIsNotNone(cs["c-nocreated"].created)
        # The stand-in counts as running: never removed, and its image stays in use.
        self.assertTrue(cs["c-broken"].running)
        p = cl.build_plan(list(cs.values()), [cl.Image("sha256:i2", ("x:1",), ago(days=90), 1)], [],
                          build_cache_bytes=0, tool_caches=[], opts=OPTS, now=NOW,
                          dir_exists=lambda p: False)
        self.assertFalse([a for a in p if a.ids and a.ids[0] in ("c-broken", "sha256:i2")])

    def test_rmi_of_an_image_already_gone_is_not_a_failure(self):
        plan = [cl.Action("image", "w:1", "x", "9d", 1, ["sha256:gone"], ["docker", "rmi", "w:1"])]
        fake = FakeDocker(rmi="Error response from daemon: No such image: w@sha256:2bd8")
        with mock.patch.object(cl, "sh", fake), \
                mock.patch.object(cl, "tag_image_id", return_value="sha256:gone"), \
                mock.patch("sys.stdout"):
            failures, _ = cl.execute(plan, fresh_plan=plan)
        self.assertEqual(failures, 0)

    def test_rmi_no_such_image_with_a_failing_inspect_stays_a_failure(self):
        # reviewer-codex + reviewer-claude (#1422): a non-zero inspect is not proof of absence.
        plan = [cl.Action("image", "w:1", "x", "9d", 1, ["sha256:gone"], ["docker", "rmi", "w:1"])]
        fake = FakeDocker(rmi="Error response from daemon: No such image: w@sha256:2bd8",
                          inspect_err="Cannot connect to the Docker daemon at unix:///var/run/docker.sock")
        with mock.patch.object(cl, "sh", fake),                 mock.patch.object(cl, "tag_image_id", return_value="sha256:gone"),                 mock.patch("sys.stdout"):
            failures, _ = cl.execute(plan, fresh_plan=plan)
        self.assertEqual(failures, 1)

    def test_rmi_no_such_image_while_the_image_is_still_there_fails(self):
        plan = [cl.Action("image", "w:1", "x", "9d", 1, ["sha256:still"], ["docker", "rmi", "w:1"])]
        fake = FakeDocker(rmi="Error response from daemon: No such image: w:1", present={"sha256:still"})
        with mock.patch.object(cl, "sh", fake), \
                mock.patch.object(cl, "tag_image_id", return_value="sha256:still"), \
                mock.patch("sys.stdout"):
            failures, _ = cl.execute(plan, fresh_plan=plan)
        self.assertEqual(failures, 1)


class HelpersTest(unittest.TestCase):
    def test_parse_size(self):
        self.assertEqual(cl.parse_size("97B"), 97)
        self.assertEqual(cl.parse_size("12.5kB"), 12_500)
        self.assertEqual(cl.parse_size("575.5MB*"), 575_500_000)
        self.assertEqual(cl.parse_size("2.645GB"), 2_645_000_000)
        self.assertEqual(cl.parse_size("0B"), 0)

    def test_parse_time_docker_and_buildx_formats(self):
        a = cl.parse_time("2026-08-22T20:37:05.637367041Z")
        b = cl.parse_time("2026-08-22 20:37:05.637367041 +0000 UTC")
        self.assertEqual(a, b)
        self.assertIsNone(cl.parse_time("0001-01-01T00:00:00Z"))

    def test_age_rendering(self):
        self.assertEqual(cl.fmt_age(timedelta(days=36)), "5w1d")
        self.assertEqual(cl.fmt_age(timedelta(days=3, hours=4)), "3d")
        self.assertEqual(cl.fmt_age(timedelta(hours=5)), "5h")

    def test_yes_aliases(self):
        for flag in ("--y", "-y", "--yes"):
            self.assertTrue(cl.parse_args([flag]).yes, flag)
        self.assertFalse(cl.parse_args([]).yes)

    def test_confirm_refuses_non_interactive_without_yes(self):
        self.assertFalse(cl.confirm(yes=False, interactive=False, ask=lambda: "y"))
        self.assertTrue(cl.confirm(yes=True, interactive=False, ask=lambda: "n"))
        self.assertTrue(cl.confirm(yes=False, interactive=True, ask=lambda: "yes"))
        self.assertFalse(cl.confirm(yes=False, interactive=True, ask=lambda: ""))
        self.assertFalse(cl.confirm(yes=False, interactive=True, ask=lambda: "no"))


# ----------------------------------------------------------------------------- --deps (worktree deps)
#
# Real directory trees in a tempdir; ages are set with os.utime. Linux-only where the code is
# (O_NOFOLLOW, /proc), which is where CI and the workers run.

import os
import re
import stat
import tempfile
import time
from unittest import mock

LINUX = hasattr(os, "O_NOFOLLOW") and os.path.isdir("/proc/self")
DAY = 86400


def write(path, text="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def age_tree(path, days):
    """Set every mtime under `path` (and `path`) to `days` ago, children before parents."""
    t = time.time() - days * DAY
    for d, dirs, files in os.walk(path, topdown=False):
        for n in files + dirs:
            os.utime(os.path.join(d, n), (t, t), follow_symlinks=False)
    os.utime(path, (t, t))


def rec(ts, msg="commit: x", old="0" * 40, new="1" * 40):
    """One reflog record as git writes it; msg=None writes none (and no tab), as git does."""
    return f"{old} {new} T <t@t> {int(ts)} +0200" + (f"\t{msg}" if msg is not None else "") + "\n"


def age_reflog(path, days):
    """Rewrite every record's timestamp in a real git reflog to `days` ago."""
    if not os.path.isfile(path):
        return
    t = int(time.time() - days * DAY)
    with open(path) as f:
        lines = f.read().split("\n")
    out = []
    for line in lines:
        head, tab, msg = line.partition("\t")
        out.append(re.sub(r" \d+ ([+-]\d{4})$", rf" {t} \1", head) + tab + msg)
    with open(path, "w") as f:
        f.write("\n".join(out))


def any_uid():
    """main() discovers worktrees only in dirs owned by uid >= 1000; test trees may be root's."""
    real = cl.load_worktrees
    return mock.patch.object(cl, "load_worktrees",
                             lambda roots, days, now, excluded=frozenset(), min_uid=0:
                             real(roots, days, now, excluded, min_uid=0))


def make_repo(path, *, linked_from=None):
    """A main checkout (.git dir) or, with linked_from, a linked worktree (.git file)."""
    os.makedirs(path, exist_ok=True)
    if linked_from:
        gd = os.path.join(linked_from, ".git", "worktrees", os.path.basename(path))
        write(os.path.join(gd, "HEAD"), "ref: refs/heads/x\n")
        write(os.path.join(path, ".git"), f"gitdir: {gd}\n")
    else:
        write(os.path.join(path, ".git", "HEAD"), "ref: refs/heads/main\n")
    write(os.path.join(path, "src", "main.py"))
    return path


@unittest.skipUnless(LINUX, "Linux-only code path")
class DepsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._tmp.name)
        self.user = os.path.join(self.root, "u")
        self.now = datetime.now(timezone.utc)
        self._roots = mock.patch.object(cl, "LINK_ROOTS", ())     # never the runner's /home
        self._roots.start()

    def tearDown(self):
        self._roots.stop()
        self._tmp.cleanup()

    def cutoff(self, days=14):
        return (self.now - timedelta(days=days)).timestamp()

    def find(self, **kw):
        return cl.find_worktrees([self.root], min_uid=0, **kw)

    # discovery

    def test_discovery_finds_main_linked_and_nested_worktrees_but_not_caches(self):
        repo = make_repo(os.path.join(self.user, "platform"))
        linked = make_repo(os.path.join(self.user, ".worktrees", "wt1"), linked_from=repo)
        nested = make_repo(os.path.join(repo, ".claude", "worktrees", "x"), linked_from=repo)
        make_repo(os.path.join(self.user, ".cache", "pkg"))                 # SKIP_NAMES
        make_repo(os.path.join(repo, "node_modules", "dep"))               # inside a dep dir
        self.assertEqual(self.find(), sorted([repo, linked, nested]))

    def test_discovery_never_enters_container_storage(self):
        repo = make_repo(os.path.join(self.user, "platform"))
        storage = os.path.join(self.user, "containerd-root")
        make_repo(os.path.join(storage, "snapshots", "1", "fs", "app"))
        self.assertEqual(self.find(excluded={storage}), [repo])

    def test_discovery_walks_only_user_owned_top_level_dirs(self):
        make_repo(os.path.join(self.user, "platform"))
        uid = os.stat(self.user).st_uid
        self.assertEqual(cl.find_worktrees([self.root], min_uid=uid + 1), [])

    # activity

    def test_idle_worktree_lists_its_dep_dirs(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, "node_modules", "a", "index.js"))
        write(os.path.join(wt, "apps", "web", "node_modules", "b", "index.js"))
        write(os.path.join(wt, ".venv", "pyvenv.cfg"))
        write(os.path.join(wt, "Cargo.toml"))
        write(os.path.join(wt, "target", "debug", "bin"))
        age_tree(wt, 30)
        w = cl.scan_worktree(wt, self.cutoff())
        self.assertIsNotNone(w.last_activity)
        self.assertEqual(sorted(os.path.relpath(d, wt) for d in w.deps),
                         [".venv", "apps/web/node_modules", "node_modules", "target"])

    def test_only_real_dep_dirs_count(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, ".venv", "notes.txt"))        # no pyvenv.cfg: someone's dir
        write(os.path.join(wt, "target", "report.html"))     # no Cargo.toml beside it
        os.makedirs(os.path.join(self.root, "elsewhere", "node_modules"))
        os.symlink(os.path.join(self.root, "elsewhere", "node_modules"),
                   os.path.join(wt, "node_modules"))
        age_tree(wt, 30)
        self.assertEqual(cl.scan_worktree(wt, self.cutoff()).deps, ())

    def test_any_recent_file_or_git_activity_makes_it_fresh(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, "node_modules", "a", "index.js"))
        age_tree(wt, 30)
        write(os.path.join(wt, "src", "deep", "new.py"))
        self.assertIsNone(cl.scan_worktree(wt, self.cutoff()).last_activity)
        age_tree(wt, 30)
        write(os.path.join(wt, ".git", "index"))
        self.assertIsNone(cl.scan_worktree(wt, self.cutoff()).last_activity)

    def test_a_gc_rewritten_reflog_does_not_make_a_worktree_fresh(self):
        # dev-worker-3, 2026-11-12: `git gc` (reflog expire --all) gave all 282 relay worktrees'
        # logs/HEAD the repack's mtime; their entries kept their own (old) times.
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, "node_modules", "a", "index.js"))
        log = os.path.join(wt, ".git", "logs", "HEAD")
        write(log, rec(time.time() - 30 * DAY) + rec(time.time() - 29 * DAY))
        age_tree(wt, 30)
        os.utime(log)                                       # the rewrite: mtime now
        w = cl.scan_worktree(wt, self.cutoff())
        self.assertIsNotNone(w.last_activity)
        self.assertLess(w.last_activity, self.now - timedelta(days=28))

    def test_a_recent_reflog_entry_is_activity_whatever_the_mtime(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, ".git", "logs", "HEAD"), rec(time.time() - 3600))
        age_tree(wt, 30)
        self.assertIsNone(cl.scan_worktree(wt, self.cutoff()).last_activity)

    def test_an_emptied_reflog_of_a_recently_active_worktree_stays_fresh_through_its_files(self):
        # `git reflog expire --expire=now --all` empties even a busy worktree's log: the reflog then
        # says nothing (0), and its recent files still do.
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, ".git", "logs", "HEAD"), "")
        age_tree(wt, 30)
        write(os.path.join(wt, "src", "edited.py"))
        self.assertIsNone(cl.scan_worktree(wt, self.cutoff()).last_activity)

    def test_an_unreadable_reflog_makes_the_worktree_fresh(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        os.makedirs(os.path.join(wt, ".git", "logs"))
        os.mkfifo(os.path.join(wt, ".git", "logs", "HEAD"))
        age_tree(wt, 30)
        self.assertIsNone(cl.scan_worktree(wt, self.cutoff()).last_activity)

    def test_a_reinstalled_dep_dir_is_activity(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, "node_modules", "a", "index.js"))
        age_tree(wt, 30)
        os.utime(os.path.join(wt, "node_modules"))
        self.assertIsNone(cl.scan_worktree(wt, self.cutoff()).last_activity)

    def test_nested_worktrees_are_judged_separately(self):
        parent = make_repo(os.path.join(self.user, "platform"))
        write(os.path.join(parent, "node_modules", "a", "i.js"))
        child = make_repo(os.path.join(parent, ".claude", "worktrees", "x"), linked_from=parent)
        write(os.path.join(child, "node_modules", "b", "i.js"))
        age_tree(parent, 30)
        write(os.path.join(child, "src", "new.py"))          # only the child is active
        p = cl.scan_worktree(parent, self.cutoff())
        self.assertEqual(p.deps, (os.path.join(parent, "node_modules"),))
        self.assertIsNone(cl.scan_worktree(child, self.cutoff()).last_activity)

    def test_an_unreadable_tree_counts_as_in_use(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, "node_modules", "a", "index.js"))
        age_tree(wt, 30)
        real = os.scandir

        def flaky(p):
            if p.endswith("/src"):
                raise PermissionError(13, "denied", p)
            return real(p)
        with mock.patch.object(cl.os, "scandir", flaky):
            self.assertIsNone(cl.scan_worktree(wt, self.cutoff()).last_activity)

    # planning

    def idle(self, name="wt"):
        wt = make_repo(os.path.join(self.user, name))
        write(os.path.join(wt, "node_modules", "a", "index.js"))
        age_tree(wt, 30)
        return wt, cl.scan_worktree(wt, self.cutoff())

    def test_plan_pins_each_dir_by_inode(self):
        wt, w = self.idle()
        plan, refused = cl.plan_deps([w], 14, self.now, set(), set())
        self.assertEqual(refused, [])
        [a] = plan
        nm = os.path.join(wt, "node_modules")
        st = os.lstat(nm)
        self.assertEqual(a.ids, [nm])
        self.assertEqual(a.fingerprint, frozenset({(nm, st.st_dev, st.st_ino)}))
        self.assertGreater(a.size, 0)

    def test_in_use_worktrees_are_not_planned(self):
        wt, w = self.idle()
        for busy, binds in (({os.path.join(wt, "src")}, set()),            # a shell's cwd
                            ({os.path.join(wt, "node_modules", "a", "x.so")}, set()),  # mapped
                            (set(), {os.path.join(wt, "src")}),             # bind of a subdir
                            (set(), {self.user})):                          # bind of a parent
            self.assertEqual(cl.plan_deps([w], 14, self.now, busy, binds)[0], [], (busy, binds))
        # A process elsewhere in the same home, or a bind of "/", does not pin it.
        plan, _ = cl.plan_deps([w], 14, self.now, {self.user, os.path.join(self.user, "other")},
                               {"/"})
        self.assertEqual(len(plan), 1)

    def test_dep_dirs_holding_a_checkout_or_a_mount_are_refused(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, "node_modules", "linked", ".git", "HEAD"))
        write(os.path.join(wt, "apps", "x", "node_modules", "a", "i.js"))
        age_tree(wt, 30)
        w = cl.scan_worktree(wt, self.cutoff())
        mounted = os.path.join(wt, "apps", "x", "node_modules", "a")
        plan, refused = cl.plan_deps([w], 14, self.now, set(), set(), mounts={mounted})
        self.assertEqual(plan, [])
        self.assertEqual(sorted(why for _, why in refused),
                         ["contains a git checkout", "has a mount inside"])

    # removal

    def remove(self, action):
        return cl.remove_deps(action, 14, self.now, set(), set(), set())

    def test_removal_takes_only_the_dep_dirs(self):
        wt, w = self.idle()
        write(os.path.join(wt, "untracked.txt"))
        age_tree(wt, 30)
        [a] = cl.plan_deps([cl.scan_worktree(wt, self.cutoff())], 14, self.now, set(), set())[0]
        self.assertEqual(self.remove(a), 1)
        self.assertEqual(sorted(os.listdir(wt)), [".git", "src", "untracked.txt"])

    def test_worktree_touched_after_the_plan_is_skipped_whole(self):
        wt, w = self.idle()
        [a] = cl.plan_deps([w], 14, self.now, set(), set())[0]
        write(os.path.join(wt, "src", "new.py"))
        self.assertIsNone(self.remove(a))
        self.assertTrue(os.path.isdir(os.path.join(wt, "node_modules")))

    def test_process_appearing_after_the_plan_skips_it(self):
        wt, w = self.idle()
        [a] = cl.plan_deps([w], 14, self.now, set(), set())[0]
        self.assertIsNone(cl.remove_deps(a, 14, self.now, {wt}, set(), set()))
        self.assertTrue(os.path.isdir(os.path.join(wt, "node_modules")))

    def test_a_checkout_cloned_into_a_dep_dir_after_the_plan_is_kept(self):
        wt, w = self.idle()
        [a] = cl.plan_deps([w], 14, self.now, set(), set())[0]
        nm = os.path.join(wt, "node_modules")
        before = os.lstat(nm)
        write(os.path.join(nm, "a", ".git", "HEAD"))      # inside node_modules/a: nm untouched
        write(os.path.join(nm, "a", "work.py"))
        os.utime(nm, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.remove(a), 0)
        self.assertTrue(os.path.isfile(os.path.join(nm, "a", "work.py")))

    def test_a_replaced_dir_is_not_the_planned_one(self):
        wt, w = self.idle()
        [a] = cl.plan_deps([w], 14, self.now, set(), set())[0]
        nm = os.path.join(wt, "node_modules")
        os.rename(nm, os.path.join(self.root, "old-nm"))
        write(os.path.join(nm, "fresh", "i.js"))
        age_tree(wt, 30)                                   # even with an old mtime
        self.assertEqual(self.remove(a), 0)
        self.assertTrue(os.path.isfile(os.path.join(nm, "fresh", "i.js")))

    def test_a_symlink_swapped_into_the_path_is_not_followed(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        write(os.path.join(wt, "apps", "web", "node_modules", "a", "i.js"))
        age_tree(wt, 30)
        [a] = cl.plan_deps([cl.scan_worktree(wt, self.cutoff())], 14, self.now, set(), set())[0]
        victim = os.path.join(self.root, "victim")
        write(os.path.join(victim, "node_modules", "keep.txt"))
        os.rename(os.path.join(wt, "apps"), os.path.join(self.root, "apps-moved"))
        os.makedirs(os.path.join(wt, "apps"))
        os.symlink(victim, os.path.join(wt, "apps", "web"))
        age_tree(wt, 30)
        nm = os.path.join(wt, "apps", "web", "node_modules")
        st = os.lstat(os.path.join(self.root, "apps-moved", "web", "node_modules"))
        with self.assertRaises(OSError):
            cl.remove_dep_dir(nm, (st.st_dev, st.st_ino))
        self.assertTrue(os.path.isfile(os.path.join(victim, "node_modules", "keep.txt")))

    def test_a_dir_replaced_between_the_check_and_the_rename_is_not_deleted(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        nm = os.path.join(wt, "node_modules")
        write(os.path.join(nm, "a", "index.js"))
        st = os.lstat(nm)
        real_rename = cl.os.rename

        def swap(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            if src == "node_modules":
                real_rename(nm, os.path.join(wt, "moved-away"))          # the checked dir leaves...
                write(os.path.join(nm, "keep", "precious.txt"))          # ...another takes its name
            return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        with mock.patch.object(cl.os, "rename", swap), mock.patch("sys.stderr", io.StringIO()):
            self.assertFalse(cl.remove_dep_dir(nm, (st.st_dev, st.st_ino)))
        # The replacement (say a consumer's fresh `npm ci`) is put back under its name.
        self.assertTrue(os.path.isfile(os.path.join(nm, "keep", "precious.txt")))
        self.assertEqual([n for n in os.listdir(wt) if n.startswith(".node_modules.cleanup-")], [])
        self.assertTrue(os.path.isfile(os.path.join(wt, "moved-away", "a", "index.js")))

    def test_a_replacement_stays_aside_when_its_name_was_taken_again(self):
        wt = make_repo(os.path.join(self.user, "wt"))
        nm = os.path.join(wt, "node_modules")
        write(os.path.join(nm, "a", "index.js"))
        st = os.lstat(nm)
        real_rename, real_stat = cl.os.rename, cl.os.stat

        def swap(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            if src == "node_modules":
                real_rename(nm, os.path.join(wt, "moved-away"))
                write(os.path.join(nm, "keep", "precious.txt"))
            return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        def stat_then_retake(path, *, dir_fd=None, follow_symlinks=True):
            r = real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
            if dir_fd is not None and str(path).startswith(".node_modules.cleanup-"):
                os.makedirs(os.path.join(nm, "third"))            # right after the moved-dir check,
                with open(os.path.join(nm, "third", "x.txt"), "w") as f:   # the name is taken again
                    f.write("x")
            return r
        with mock.patch.object(cl.os, "rename", swap), mock.patch.object(cl.os, "stat", stat_then_retake), \
                mock.patch("sys.stderr", io.StringIO()):
            self.assertFalse(cl.remove_dep_dir(nm, (st.st_dev, st.st_ino)))
        [left] = [n for n in os.listdir(wt) if n.startswith(".node_modules.cleanup-")]
        self.assertTrue(os.path.isfile(os.path.join(wt, left, "keep", "precious.txt")))
        self.assertTrue(os.path.isfile(os.path.join(nm, "third", "x.txt")))

    # CLI

    def test_no_docker_without_deps_has_nothing_to_do(self):
        self.assertEqual(cl.main(["--no-docker"]), 2)

    @unittest.skipIf(LINUX and os.geteuid() == 0, "the root check cannot fail as root")
    def test_deps_removal_needs_root(self):
        with mock.patch.object(cl.shutil, "which", return_value="/usr/bin/docker"):
            self.assertEqual(cl.main(["--deps", "--y", "--no-docker"]), 2)

    def test_no_docker_dry_run_never_runs_docker(self):
        calls = []
        with mock.patch.object(cl, "sh", side_effect=lambda a, check=True: calls.append(a)), \
                mock.patch.object(cl.shutil, "which", return_value=None):
            rc = cl.main(["--no-docker", "--deps", "--dry-run", "--deps-roots", self.root])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])

    def test_failed_docker_ps_is_not_no_containers(self):
        r = mock.Mock(returncode=1, stdout="", stderr="Cannot connect")
        with mock.patch.object(cl, "sh", return_value=r), \
                mock.patch.object(cl.shutil, "which", return_value="/usr/bin/docker"):
            with self.assertRaises(RuntimeError):
                cl.bind_mount_sources()


# ----------------------------------------------------------------------------- --worktrees
#
# Real git (2.43 in CI and on the workers): a bare repo the clone pushes to, linked worktrees made
# with `git worktree add`, real `git worktree remove`. `origin` carries a NETWORK url (pushes go to
# the bare repo through pushurl): a local-path remote proves nothing. git runs as the test user
# (run_git runs it directly when the caller owns the tree).

import shutil as _shutil
import subprocess as _sp

HAVE_GIT = _shutil.which("git") is not None
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main",
          "-c", "commit.gpgsign=false", "-c", "protocol.file.allow=always"]


def git(cwd, *args):
    r = _sp.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


@unittest.skipUnless(LINUX and HAVE_GIT, "Linux + git")
class WorktreesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._tmp.name)
        self.user = os.path.join(self.root, "u")
        self.now = datetime.now(timezone.utc)
        self._uid = mock.patch.object(cl, "MIN_UID", 0)
        self._uid.start()
        self._roots = mock.patch.object(cl, "LINK_ROOTS", ())     # never the runner's /home
        self._roots.start()
        self.bare = os.path.join(self.root, "remote.git")
        git(self.root, "init", "-q", "--bare", self.bare)
        self.repo = os.path.join(self.user, "platform")
        os.makedirs(self.user)
        git(self.user, "clone", "-q", self.bare, self.repo)
        git(self.repo, "config", "remote.origin.url", "https://forge.invalid/cchifor/platform.git")
        git(self.repo, "config", "remote.origin.pushurl", self.bare)
        write(os.path.join(self.repo, "app.py"), "a\n")
        write(os.path.join(self.repo, ".gitignore"), "node_modules/\n.env\n*.log\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "push", "-q", "origin", "HEAD:main")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    def tearDown(self):
        self._roots.stop()
        self._uid.stop()
        self._tmp.cleanup()

    def worktree(self, name, *, push=True, change=True):
        wt = os.path.join(self.user, ".worktrees", name)
        git(self.repo, "worktree", "add", "-q", "-b", name, wt)
        if change:
            write(os.path.join(wt, f"{name}.py"), "x\n")
            git(wt, "add", "-A")
            git(wt, "commit", "-qm", name)
        if push:
            git(wt, "push", "-q", "origin", name)
        return wt

    def squash_merge(self, *files):
        for f in files:
            write(os.path.join(self.repo, f), "x\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "squash (#1)")
        git(self.repo, "push", "-q", "origin", "HEAD:main")

    def age(self, wt, days):
        # Real git wrote the reflog entries just now: age them too, or every worktree is fresh.
        age_tree(wt, days)
        age_reflog(os.path.join(cl.git_dir(wt), "logs", "HEAD"), days)
        age_tree(cl.git_dir(wt), days)

    def plan(self, *paths, busy=frozenset(), claims=frozenset(), mounts=frozenset()):
        ws = [cl.scan_worktree(p, (self.now - timedelta(days=3)).timestamp()) for p in paths]
        return cl.plan_worktrees(ws, 30, 3, self.now, set(busy), set(claims), set(mounts))

    def rules(self, plan):
        return [(a.label, a.detail.split(",")[0]) for a in plan]

    # planning

    def test_clean_pushed_worktree_idle_30_days_is_stale(self):
        wt = self.worktree("feat")
        write(os.path.join(wt, "node_modules", "a", "i.js"))       # disposable ignored
        write(os.path.join(wt, "npm-debug.log"))
        self.age(wt, 40)
        plan, kept = self.plan(wt)
        self.assertEqual(self.rules(plan), [(wt, "stale")])
        self.assertEqual(kept, [])
        self.assertGreater(plan[0].size, 0)

    def test_unmerged_worktree_idle_less_than_30_days_is_left_alone_silently(self):
        wt = self.worktree("feat")
        self.age(wt, 20)
        self.assertEqual(self.plan(wt), ([], []))

    def test_squash_merged_worktree_goes_after_3_days(self):
        wt = self.worktree("feat", push=False)
        self.squash_merge("feat.py")
        self.age(wt, 5)
        self.assertEqual(self.rules(self.plan(wt)[0]), [(wt, "merged")])

    def test_gc_rewriting_every_worktree_reflog_leaves_them_idle(self):
        merged = self.worktree("merged", push=False)
        self.squash_merge("merged.py")
        stale = self.worktree("stale")
        self.age(merged, 5)
        self.age(stale, 40)
        logs = [os.path.join(cl.git_dir(w), "logs", "HEAD") for w in (merged, stale)]
        before = [os.lstat(p).st_mtime for p in logs]
        # What gc's housekeeping does: expire every worktree's reflog (dropping nothing here).
        git(self.repo, "reflog", "expire", "--all", "--expire=never", "--expire-unreachable=never")
        git(self.repo, "-c", "gc.reflogExpire=never", "-c", "gc.reflogExpireUnreachable=never",
            "gc", "-q")
        self.assertTrue(all(os.path.getsize(p) > 0 for p in logs))           # entries survived
        self.assertTrue(all(os.lstat(p).st_mtime > b + DAY for p, b in zip(logs, before)))
        self.assertEqual(sorted(self.rules(self.plan(merged, stale)[0])),
                         sorted([(merged, "merged"), (stale, "stale")]))
        # Expiring everything empties the logs: an empty reflog is no activity, not "now".
        git(self.repo, "reflog", "expire", "--all", "--expire=now", "--expire-unreachable=now")
        self.assertEqual([os.path.getsize(p) for p in logs], [0, 0])
        self.assertEqual(sorted(self.rules(self.plan(merged, stale)[0])),
                         sorted([(merged, "merged"), (stale, "stale")]))

    def test_partly_merged_worktree_is_not_merged(self):
        wt = self.worktree("feat", push=False)
        write(os.path.join(wt, "more.py"), "y\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "more")
        self.squash_merge("feat.py")                                  # only the first commit
        self.age(wt, 5)
        self.assertEqual(self.plan(wt), ([], []))

    def test_a_custom_merge_driver_voids_the_merge_proof_but_not_the_stale_rule(self):
        wt = self.worktree("feat", push=False)
        self.squash_merge("feat.py")
        git(self.repo, "config", "merge.ours.driver", "true")
        self.age(wt, 5)
        self.assertEqual(self.plan(wt), ([], []))
        pushed = self.worktree("pushed")
        self.age(pushed, 40)
        self.assertEqual(self.rules(self.plan(pushed)[0]), [(pushed, "stale")])

    def test_only_regenerable_ignored_paths_are_disposable(self):
        wt = self.worktree("feat")
        write(os.path.join(wt, "Cargo.toml"))
        for entry in ("node_modules/", "apps/web/dist/", "dist-portable/", "npm-debug.log",
                      "a/b/x.pyc", "pkg.egg-info/", ".coverage", ".coverage.host.1.x",
                      "test-results-diag/", "target/"):
            self.assertTrue(cl.disposable(wt, entry), entry)
        for entry in (".env", "dist-backup/", "archive.log/", "local.db", "secrets/",
                      "venv/"):                                       # no pyvenv.cfg
            self.assertFalse(cl.disposable(wt, entry), entry)

    def test_an_old_in_place_dependency_write_does_not_block_the_stale_rule(self):
        wt = self.worktree("feat")
        dep = os.path.join(wt, "node_modules", "a", "i.js")
        write(dep)
        self.age(wt, 40)
        t = time.time() - 35 * DAY                       # newer than the shallow scan saw...
        os.utime(dep, (t, t))                            # ...but still past the 30-day rule
        self.assertEqual(self.rules(self.plan(wt)[0]), [(wt, "stale")])

    def test_a_worktree_vanishing_or_a_git_timeout_mid_plan_does_not_abort_the_scan(self):
        gone, slow, fine = (self.worktree(n) for n in ("gone", "slow", "fine"))
        for p in (gone, slow, fine):
            self.age(p, 40)
        real_inspect, real_git = cl.inspect_worktree, cl.GIT

        def vanish(path, cutoff):
            r = real_inspect(path, cutoff)
            if path == gone:
                _shutil.rmtree(path)
            return r

        def stall(uid, args, cwd):
            if cwd == slow and args[:1] == ["symbolic-ref"]:
                raise _sp.TimeoutExpired(args, 300)
            return real_git(uid, args, cwd)
        with mock.patch.object(cl, "inspect_worktree", vanish), mock.patch.object(cl, "GIT", stall):
            plan, kept = self.plan(gone, slow, fine)
        self.assertEqual(self.rules(plan), [(fine, "stale")])
        self.assertEqual(sorted(dict(kept)), sorted([gone, slow]))

    def test_all_lists_every_worktree_row(self):
        plan = [cl.Action("worktree", f"/w/{i}", "merged, b", "5d", 1) for i in range(12)]
        self.assertEqual(len(cl.display_rows(plan, True)), 12)
        self.assertEqual(len(cl.display_rows(plan, False)), cl.IMAGE_ROWS + 1)   # + "N more"

    def test_a_local_path_remote_proves_nothing(self):
        wt = self.worktree("feat", push=False)
        git(self.repo, "remote", "add", "fork", self.bare)
        git(wt, "push", "-q", "fork", "feat")
        git(self.repo, "fetch", "-q", "fork")
        self.age(wt, 40)
        plan, kept = self.plan(wt)
        self.assertEqual(plan, [])
        self.assertIn("not on any remote branch", dict(kept)[wt])

    def test_a_file_url_remote_proves_nothing_for_either_rule(self):
        git(self.repo, "config", "remote.origin.url", "file://" + self.bare)
        merged = self.worktree("merged", push=False)
        self.squash_merge("merged.py")
        stale = self.worktree("stale")
        self.age(merged, 5)
        self.age(stale, 40)
        plan, kept = self.plan(merged, stale)
        self.assertEqual(plan, [])
        self.assertIn("not on any remote branch", dict(kept)[stale])
        self.assertTrue(cl.NETWORK_URL.match("git@git.chifor.me:cchifor/ailab.git"))
        self.assertTrue(cl.NETWORK_URL.match("https://git.chifor.me/cchifor/ailab.git"))
        self.assertFalse(cl.NETWORK_URL.match("/srv/repo.git"))

    def test_unsafe_worktrees_are_kept_with_the_reason(self):
        cases = {}

        def case(name, why, push=True):
            cases[self.worktree(name, push=push)] = why
            return list(cases)[-1]

        wt = case("dirty", "uncommitted changes")
        write(os.path.join(wt, "app.py"), "changed\n")
        wt = case("untracked", "uncommitted changes")
        write(os.path.join(wt, "notes.txt"))
        wt = case("dotenv", "ignored .env may matter")
        write(os.path.join(wt, ".env"), "TOKEN=x\n")
        wt = case("assumed", "assume-unchanged")
        git(wt, "update-index", "--assume-unchanged", "app.py")
        write(os.path.join(wt, "app.py"), "hidden edit\n")
        wt = case("skipped", "skip-worktree")
        git(wt, "update-index", "--skip-worktree", "app.py")
        case("local", "HEAD is not on any remote branch", push=False)
        wt = case("rebasing", "rebase-merge in progress")
        os.makedirs(os.path.join(cl.git_dir(wt), "rebase-merge"))
        wt = case("picking", "sequencer in progress")
        os.makedirs(os.path.join(cl.git_dir(wt), "sequencer"))
        wt = case("locked", "locked")
        git(self.repo, "worktree", "lock", wt)
        wt = case("bisect", "worktree-private refs")
        write(os.path.join(cl.git_dir(wt), "refs", "bisect", "bad"), "0" * 40 + "\n")
        wt = case("nested", "contains another checkout")
        git(self.root, "init", "-q", os.path.join(wt, "node_modules", "dep"))  # an ignored clone
        wt = case("fresh-dep", "modified recently")
        write(os.path.join(wt, "node_modules", "a", "i.js"))
        case("busy", "in use")
        case("composed", "in use")
        for p in cases:
            self.age(p, 40)
        os.utime(os.path.join(self.user, ".worktrees", "fresh-dep", "node_modules", "a", "i.js"))
        plan, kept = self.plan(*cases, busy={os.path.join(self.user, ".worktrees", "busy", "x")},
                               claims={os.path.join(self.user, ".worktrees", "composed")})
        self.assertEqual(plan, [])
        got = dict(kept)
        for p, why in cases.items():
            self.assertIn(why, got.get(p, ""), p)

    def test_a_bare_repository_under_an_ignored_build_dir_is_kept(self):
        wt = self.worktree("feat")
        write(os.path.join(self.repo, ".git", "info", "exclude"), "build/\n")   # ignored, disposable
        git(self.root, "init", "-q", "--bare", os.path.join(wt, "build", "mirror.git"))
        self.age(wt, 40)
        plan, kept = self.plan(wt)
        self.assertEqual(plan, [])
        self.assertIn("contains a git repository (build/mirror.git)", dict(kept)[wt])

    def test_a_dot_git_changed_between_judgement_and_removal_skips_it(self):
        wt = self.worktree("feat")
        self.age(wt, 40)
        [a], _ = self.plan(wt)
        real = cl.linked_worktree
        calls = []

        def flip(path):                                  # fine for the re-judge, broken after
            calls.append(path)
            return real(path) if len(calls) == 1 else (None, "unreadable .git")
        with mock.patch.object(cl, "linked_worktree", flip):
            self.assertIsNone(self.removal(a))
        self.assertTrue(os.path.isdir(wt))

    def test_a_shallow_repository_is_kept(self):
        wt = self.worktree("feat")
        write(os.path.join(self.repo, ".git", "shallow"), "0" * 40 + "\n")
        self.age(wt, 40)
        self.assertIn("shallow", dict(self.plan(wt)[1])[wt])

    def test_main_clone_and_submodule_are_never_candidates_nor_reported(self):
        sub = os.path.join(self.repo, "vendor", "lib")
        write(os.path.join(self.repo, ".git", "modules", "lib", "HEAD"), "ref: refs/heads/main\n")
        write(os.path.join(sub, ".git"), "gitdir: ../../.git/modules/lib\n")
        self.age(self.repo, 40)
        self.assertEqual(self.plan(self.repo, sub), ([], []))

    def test_a_fifo_or_symlink_dot_git_is_never_opened(self):
        fifo = os.path.join(self.user, "fifo")
        os.makedirs(fifo)
        os.mkfifo(os.path.join(fifo, ".git"))                # open() would block forever
        link = os.path.join(self.user, "link")
        os.makedirs(link)
        write(os.path.join(self.root, "elsewhere"), "gitdir: /etc\n")
        os.symlink(os.path.join(self.root, "elsewhere"), os.path.join(link, ".git"))
        for p in (fifo, link):
            age_tree(p, 40)
        plan, kept = self.plan(fifo, link)
        self.assertEqual(plan, [])
        self.assertEqual(sorted(dict(kept).values()), ["unreadable .git", "unreadable .git"])

    def test_moved_worktree_is_not_touched(self):
        wt = self.worktree("feat")
        moved = os.path.join(self.user, "moved")
        os.rename(wt, moved)
        self.age(moved, 40)
        plan, kept = self.plan(moved)
        self.assertEqual(plan, [])
        self.assertIn("does not point back", dict(kept)[moved])

    def test_inspection_does_not_touch_the_index(self):
        wt = self.worktree("feat")
        self.age(wt, 40)
        index = os.path.join(cl.git_dir(wt), "index")
        before = os.lstat(index).st_mtime_ns
        self.plan(wt)
        self.assertEqual(os.lstat(index).st_mtime_ns, before)

    def test_as_root_git_runs_as_the_owner_through_an_absolute_runuser(self):
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            return _sp.CompletedProcess(cmd, 0, "", "")
        import pwd
        nobody = pwd.getpwnam("nobody")                       # any uid but root's
        with mock.patch.object(cl.os, "geteuid", return_value=0), \
                mock.patch.object(cl.subprocess, "run", run), \
                mock.patch.dict(os.environ, {"GIT_DIR": "/elsewhere"}):
            cl.run_git(nobody.pw_uid, ["status"], self.repo)
        [(cmd, kw)] = calls
        self.assertTrue(os.path.isabs(cmd[0]) and cmd[0].endswith("/runuser"), cmd)
        self.assertEqual(cmd[1:5], ["-u", "nobody", "--", "git"])
        self.assertIn("core.fsmonitor=false", cmd)
        self.assertEqual(kw["env"]["HOME"], nobody.pw_dir)
        self.assertEqual(kw["env"]["GIT_OPTIONAL_LOCKS"], "0")
        self.assertNotIn("GIT_DIR", kw["env"])
        self.assertIs(kw["stdin"], _sp.DEVNULL)

    def test_nobody_and_service_accounts_are_not_regular_owners(self):
        with mock.patch.object(cl, "MIN_UID", 1000):
            self.assertIsNone(cl.account(0))
            self.assertIsNone(cl.account(999))
            self.assertIsNone(cl.account(65534))

    # removal

    def removal(self, a, busy=frozenset(), claims=frozenset()):
        return cl.remove_worktree(a, 30, 3, self.now, set(busy), set(claims), set())

    def test_removal_deletes_the_worktree_but_keeps_the_branch_and_siblings(self):
        wt = self.worktree("feat")
        sibling = self.worktree("other")
        write(os.path.join(wt, "node_modules", "a", "i.js"))
        self.age(wt, 40)
        [a], _ = self.plan(wt)
        self.assertEqual(self.removal(a), "")
        self.assertFalse(os.path.exists(wt))
        self.assertIn("feat", git(self.repo, "branch", "--list", "feat"))
        self.assertNotIn(wt, git(self.repo, "worktree", "list"))
        self.assertEqual(git(sibling, "status", "--porcelain"), "")

    def test_worktree_made_dirty_after_the_plan_is_kept(self):
        wt = self.worktree("feat")
        self.age(wt, 40)
        [a], _ = self.plan(wt)
        write(os.path.join(wt, "notes.txt"))
        self.age(wt, 40)                                     # even with old mtimes
        self.assertIsNone(self.removal(a))
        self.assertTrue(os.path.isfile(os.path.join(wt, "notes.txt")))

    def test_worktree_picked_up_after_the_plan_is_kept(self):
        wt = self.worktree("feat")
        self.age(wt, 40)
        [a], _ = self.plan(wt)
        self.assertIsNone(self.removal(a, busy={wt}))
        self.assertIsNone(self.removal(a, claims={wt}))
        self.assertTrue(os.path.isdir(wt))

    def test_replaced_worktree_dir_or_moved_head_is_not_the_planned_one(self):
        wt = self.worktree("feat")
        self.age(wt, 40)
        [a], _ = self.plan(wt)
        git(wt, "checkout", "-q", "--detach", "main")       # HEAD moved, still clean + on remote
        self.age(wt, 40)
        self.assertIsNone(self.removal(a))
        self.assertTrue(os.path.isdir(wt))

    # CLI

    def test_bad_thresholds_are_refused(self):
        for extra in (["--merged-days", "40"], ["--worktree-days", "0"], ["--deps-days", "0"]):
            self.assertEqual(cl.main(["--no-docker", "--worktrees", "--dry-run", *extra]), 2)

    def test_no_docker_worktrees_dry_run_lists_and_removes_nothing(self):
        wt = self.worktree("feat")
        self.age(wt, 40)
        with mock.patch.object(cl.shutil, "which", return_value=None), \
                mock.patch.object(cl, "container_roots", return_value=set()), \
                mock.patch.object(cl, "find_worktrees", return_value=[self.repo, wt]):
            rc = cl.main(["--no-docker", "--worktrees", "--dry-run", "--deps-roots", self.root])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isdir(wt))

    def test_combined_run_does_not_also_plan_deps_of_a_worktree_going_whole(self):
        wt = self.worktree("feat")
        write(os.path.join(wt, "node_modules", "a", "i.js"))
        self.age(wt, 40)
        seen = []
        real = cl.plan_deps

        def spy(worktrees, *a, **kw):
            seen.extend(w.path for w in worktrees)
            return real(worktrees, *a, **kw)
        with mock.patch.object(cl.shutil, "which", return_value=None), \
                mock.patch.object(cl, "container_roots", return_value=set()), \
                mock.patch.object(cl, "find_worktrees", return_value=[wt]), \
                mock.patch.object(cl, "plan_deps", spy):
            rc = cl.main(["--no-docker", "--worktrees", "--deps", "--dry-run",
                          "--deps-roots", self.root])
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [])

    def test_failed_docker_ps_is_not_no_containers(self):
        r = mock.Mock(returncode=1, stdout="", stderr="Cannot connect")
        with mock.patch.object(cl, "sh", return_value=r), \
                mock.patch.object(cl.shutil, "which", return_value="/usr/bin/docker"):
            with self.assertRaises(RuntimeError):
                cl.container_claims()

    def test_stopped_containers_and_compose_workdirs_claim_their_paths(self):
        ps = mock.Mock(returncode=0, stdout="a\nb\n", stderr="")
        inspect = mock.Mock(returncode=0, stderr="", stdout=json.dumps([
            {"Mounts": [{"Type": "bind", "Source": "/w/one"}, {"Type": "volume", "Source": "/v"}],
             "Config": {"Labels": {}}},
            {"Mounts": [], "Config": {"Labels": {cl.WORKDIR: "/w/two"}}}]))
        with mock.patch.object(cl, "sh", side_effect=[ps, inspect]) as sh, \
                mock.patch.object(cl.shutil, "which", return_value="/usr/bin/docker"):
            self.assertEqual(cl.container_claims(), {"/w/one", "/w/two"})
        self.assertIn("-aq", sh.call_args_list[0].args[0])

    def test_a_container_gone_between_ps_and_inspect_does_not_abort(self):
        ps = mock.Mock(returncode=0, stdout="a\nb\n", stderr="")
        inspect = mock.Mock(returncode=1, stderr="Error: No such object: b\n", stdout=json.dumps([
            {"Mounts": [{"Type": "bind", "Source": "/w/one"}], "Config": {"Labels": {}}}]))
        with mock.patch.object(cl, "sh", side_effect=[ps, inspect]), \
                mock.patch.object(cl.shutil, "which", return_value="/usr/bin/docker"):
            self.assertEqual(cl.container_claims(), {"/w/one"})
        other = mock.Mock(returncode=1, stderr="Cannot connect to the Docker daemon\n", stdout="[]")
        with mock.patch.object(cl, "sh", side_effect=[ps, other]), \
                mock.patch.object(cl.shutil, "which", return_value="/usr/bin/docker"):
            with self.assertRaises(RuntimeError):
                cl.container_claims()

    # a worktree another tree links into (2026-11-12)

    def test_a_worktree_another_tree_links_into_is_kept_whatever_its_idle_age(self):
        stale = self.worktree("stale")
        merged = self.worktree("merged", push=False)
        self.squash_merge("merged.py")
        consumer = make_repo(os.path.join(self.user, "consumer"))
        os.symlink(os.path.join(stale, "stale.py"), os.path.join(consumer, "lib.py"))
        os.symlink(merged, os.path.join(consumer, "merged-tree"))
        self.age(stale, 40)
        self.age(merged, 5)
        inv = cl.Inventory([self.root], set())

        ws = [cl.scan_worktree(p, (self.now - timedelta(days=3)).timestamp()) for p in (stale, merged)]
        plan, kept = cl.plan_worktrees(ws, 30, 3, self.now, set(), set(), set(), linked=inv.linked)
        self.assertEqual(plan, [])
        self.assertEqual(sorted(p for p, _ in kept), sorted([stale, merged]))
        self.assertTrue(all(why.startswith("linked from 1 path") for _, why in kept), kept)

    def test_a_link_made_after_the_scan_stops_the_worktree_removal(self):
        stale = self.worktree("stale")
        self.age(stale, 40)
        clock = [1000.0]
        inv = cl.Inventory([self.root], set(), monotonic=lambda: clock[0])
        ws = [cl.scan_worktree(stale, (self.now - timedelta(days=3)).timestamp())]
        plan, _ = cl.plan_worktrees(ws, 30, 3, self.now, set(), set(), set(), linked=inv.linked)
        self.assertEqual(self.rules(plan), [(stale, "stale")])
        link = os.path.join(self.user, "uses-stale.py")
        os.symlink(os.path.join(stale, "stale.py"), link)
        clock[0] += cl.INDEX_MAX_AGE + 1
        inv.ready()                                     # the caller's part, before its snapshots
        self.assertIsNone(cl.remove_worktree(plan[0], 30, 3, self.now, set(), set(), set(), inv))
        self.assertTrue(os.path.isdir(stale))
        self.assertEqual(inv.at_removal, [(stale, f"linked from 1 path(s), e.g. {link}")])

    def test_a_process_that_starts_during_the_refresh_stops_the_worktree_removal(self):
        stale = self.worktree("stale")
        self.age(stale, 40)
        clock = [1000.0]
        inv = cl.Inventory([self.root], set(), monotonic=lambda: clock[0])
        ws = [cl.scan_worktree(stale, (self.now - timedelta(days=3)).timestamp())]
        plan, _ = cl.plan_worktrees(ws, 30, 3, self.now, set(), set(), set(), linked=inv.linked)
        self.assertEqual(self.rules(plan), [(stale, "stale")])
        clock[0] += cl.INDEX_MAX_AGE + 1
        started = []
        real = cl.link_index

        def walk_while_a_shell_cds_in(*a, **kw):
            started.append(stale)
            return real(*a, **kw)
        with mock.patch.object(cl, "link_index", side_effect=walk_while_a_shell_cds_in), \
                mock.patch.object(cl, "busy_paths", side_effect=lambda: set(started)), \
                mock.patch.object(cl.shutil, "which", return_value=None), \
                mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cl.execute(plan, plan, worktree_days=30, merged_days=3, inventory=inv), (0, 1))
        self.assertTrue(os.path.isdir(stale))

    def test_a_worktree_that_fails_inspection_never_costs_an_inventory(self):
        stale = self.worktree("stale")
        write(os.path.join(stale, "node_modules", "a", "index.js"))
        self.age(stale, 40)
        with open(os.path.join(stale, "node_modules", "a", "index.js"), "a") as f:
            f.write("// written deep in node_modules: the scan cannot see it, inspection does\n")
        linked = mock.Mock(return_value=[])
        ws = [cl.scan_worktree(stale, (self.now - timedelta(days=3)).timestamp())]
        self.assertIsNotNone(ws[0].last_activity)
        plan, _ = cl.plan_worktrees(ws, 30, 3, self.now, set(), set(), set(), linked=linked)
        self.assertEqual(plan, [])
        linked.assert_not_called()

    def test_a_kept_linked_worktree_keeps_its_unlinked_deps_eligible(self):
        stale = self.worktree("stale")
        write(os.path.join(stale, "docs", "x.md"))
        git(stale, "add", "-A")
        git(stale, "commit", "-qm", "docs")
        git(stale, "push", "-q", "origin", "stale")
        write(os.path.join(stale, "node_modules", "a", "i.js"))
        os.symlink(os.path.join(stale, "docs"), os.path.join(self.user, "docs-link"))
        self.age(stale, 40)
        out = io.StringIO()
        with any_uid(), mock.patch.object(cl.shutil, "which", return_value=None), \
                mock.patch("sys.stdout", out):
            rc = cl.main(["--no-docker", "--worktrees", "--deps", "--dry-run", "--deps-days", "3",
                          "--deps-roots", self.root])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn(f"Kept worktree {stale}", text)
        self.assertIn("node_modules", text)                         # its deps are planned
        self.assertIn("Linked from other trees, not removed: 0 dep dir(s), 1 worktree(s)", text)


# ----------------------------------------------------------------------------- reflog entry times

@unittest.skipUnless(LINUX, "Linux-only code path")
class ReflogTimeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.log = os.path.join(os.path.realpath(self._tmp.name), "logs", "HEAD")
        self.now = time.time()

    def tearDown(self):
        self._tmp.cleanup()

    def put(self, text, mtime=None):
        write(self.log, text)
        if mtime is not None:
            os.utime(self.log, (mtime, mtime))

    def test_the_newest_entry_counts_not_the_files_mtime(self):
        self.put(rec(self.now - 30 * DAY) + rec(self.now - 20 * DAY))   # mtime now: a gc rewrite
        self.assertEqual(cl.reflog_time(self.log), int(self.now - 20 * DAY))

    def test_an_older_dated_last_entry_does_not_hide_a_newer_one(self):
        self.put(rec(self.now - DAY) + rec(self.now - 30 * DAY))
        self.assertEqual(cl.reflog_time(self.log), int(self.now - DAY))

    def test_an_entry_without_a_message_and_sha256_ids_parse(self):
        self.put(rec(self.now - 9 * DAY, msg=None))
        self.assertEqual(cl.reflog_time(self.log), int(self.now - 9 * DAY))
        self.put(rec(self.now - 8 * DAY, old="0" * 64, new="2" * 64))
        self.assertEqual(cl.reflog_time(self.log), int(self.now - 8 * DAY))

    def test_no_reflog_and_an_empty_one_are_no_activity(self):
        self.assertEqual(cl.reflog_time(self.log), 0)
        self.put("")
        self.assertEqual(cl.reflog_time(self.log), 0)

    def test_an_append_in_progress_is_unknown(self):
        self.put(rec(self.now - 30 * DAY) + rec(self.now - 30 * DAY)[:-12])
        self.assertIsNone(cl.reflog_time(self.log))

    def test_a_malformed_last_record_falls_back_to_the_mtime(self):
        self.put(rec(self.now - 30 * DAY) + "not a reflog record\n", mtime=self.now - 2 * DAY)
        self.assertAlmostEqual(cl.reflog_time(self.log), self.now - 2 * DAY, delta=2)

    def test_a_record_longer_than_the_tail_falls_back_to_the_mtime(self):
        self.put(rec(self.now - 30 * DAY, msg="m" * (cl.REFLOG_TAIL + 10)), mtime=self.now - 2 * DAY)
        self.assertAlmostEqual(cl.reflog_time(self.log), self.now - 2 * DAY, delta=2)

    def test_only_the_tail_is_read_and_its_leading_fragment_dropped(self):
        body = "".join(rec(self.now - (40 - i % 5) * DAY, msg="x" * 200) for i in range(600))
        self.put(body + rec(self.now - 3 * DAY))
        self.assertGreater(len(body), cl.REFLOG_TAIL)
        self.assertEqual(cl.reflog_time(self.log), int(self.now - 3 * DAY))

    def test_a_fifo_or_a_symlink_is_unknown(self):
        os.makedirs(os.path.dirname(self.log))
        os.mkfifo(self.log)
        self.assertIsNone(cl.reflog_time(self.log))
        os.remove(self.log)
        real = self.log + ".real"
        write(real, rec(self.now - 30 * DAY))
        os.symlink(real, self.log)
        self.assertIsNone(cl.reflog_time(self.log))

    def test_a_future_entry_counts_as_now(self):
        self.put(rec(self.now + 10 * DAY))
        self.assertAlmostEqual(cl.reflog_time(self.log), time.time(), delta=5)

    def test_a_window_that_starts_exactly_on_a_record_keeps_it(self):
        first = rec(self.now - DAY, msg="")                          # the newest, then older ones
        filler = "".join(rec(self.now - 30 * DAY, msg="x" * 200) for _ in range(200))
        pad = cl.REFLOG_TAIL - len(first) - len(filler)
        self.assertGreater(pad, 0)
        window = rec(self.now - DAY, msg="p" * pad) + filler          # exactly REFLOG_TAIL bytes
        self.assertEqual(len(window), cl.REFLOG_TAIL)
        self.put("".join(rec(self.now - 40 * DAY) for _ in range(10)) + window)
        self.assertEqual(cl.reflog_time(self.log), int(self.now - DAY))

    def test_the_window_is_bounded_a_known_limit(self):
        # A recent entry followed by more than REFLOG_TAIL bytes of OLDER-dated ones is not seen.
        # Git appends in time order; this takes backdated identities or a clock jump.
        older = "".join(rec(self.now - 30 * DAY, msg="x" * 200) for _ in range(400))
        self.put(rec(self.now - DAY) + older)
        self.assertGreater(len(older), cl.REFLOG_TAIL)
        self.assertEqual(cl.reflog_time(self.log), int(self.now - 30 * DAY))


# ----------------------------------------------------------------------------- links into candidates
#
# 2026-11-12, dev-worker-3: the relay agent symlinks new worktrees' node_modules (whole, or per
# entry) and target/debug into OLDER worktrees' dirs. Removing one idle-by-its-own-clock source
# left 4,793 links in ~60 worktrees dangling.

@unittest.skipUnless(LINUX, "Linux-only code path")
class LinkGuardTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._tmp.name)
        self.user = os.path.join(self.root, "u")
        self.src = make_repo(os.path.join(self.user, "src"))
        self.nm = os.path.join(self.src, "node_modules")
        write(os.path.join(self.nm, "a", "index.js"))
        write(os.path.join(self.nm, "a", "bin.js"))
        write(os.path.join(self.nm, "@s", "p", "index.js"))
        self.consumer = make_repo(os.path.join(self.user, "consumer"))
        self.now = datetime.now(timezone.utc)
        self._roots = mock.patch.object(cl, "LINK_ROOTS", ())     # never the runner's /home
        self._roots.start()

    def tearDown(self):
        self._roots.stop()
        self._tmp.cleanup()

    def linked(self, cand=None, wt=None):
        return cl.Inventory([self.root], set()).linked(cand or self.nm, wt or self.src)

    def link(self, target, *where):
        path = os.path.join(*where)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(target, path)
        return path

    def test_nothing_links_in(self):
        self.assertEqual(self.linked(), [])

    def test_whole_dir_per_entry_scoped_and_relative_links_count(self):
        for target, where in [
                (self.nm, (self.consumer, "node_modules")),
                (os.path.join(self.nm, "a"), (self.consumer, "web", "node_modules", "a")),
                (os.path.join(self.nm, "@s", "p"), (self.consumer, "x", "node_modules", "@s", "p")),
                ("../../src/node_modules/a", (self.consumer, "rel", "a"))]:
            with self.subTest(where=where[1:]):
                link = self.link(target, *where)
                self.assertEqual(self.linked(), [link])
                os.remove(link)

    def test_deep_links_inside_dependency_and_cache_dirs_count(self):
        write(os.path.join(self.consumer, "Cargo.toml"))
        for where in [(self.consumer, "node_modules", ".bin", "tool"),
                      (self.consumer, "node_modules", "b", "node_modules", "a"),
                      (self.consumer, ".venv", "bin", "tool"),
                      (self.consumer, "target", "debug", "deps", "tool"),
                      (self.user, ".cache", "k", "deep", "tool"),
                      (self.root, "shared", "tool")]:
            with self.subTest(where=where[1:]):
                link = self.link(os.path.join(self.nm, "a", "bin.js"), *where)
                self.assertEqual(self.linked(), [link])
                os.remove(link)

    def test_chains_and_symlinked_components_are_followed(self):
        hop = self.link(self.nm, self.user, "other", "node_modules")
        first = self.link(os.path.join(self.user, "other", "node_modules"), self.consumer, "node_modules")
        self.assertEqual(sorted(self.linked()), sorted([hop, first]))
        os.remove(first)
        os.remove(hop)
        alias = self.link(self.user, self.root, "alias")
        via = self.link(os.path.join(alias, "src", "node_modules", "a"), self.consumer, "a")
        self.assertEqual(sorted(self.linked()), [via])

    def test_dotdot_after_a_symlinked_component_resolves_like_the_kernel(self):
        # alias -> u/a/b, so alias/../src is u/a/src; lexically it would be <root>/src.
        other = make_repo(os.path.join(self.user, "a", "src"))
        write(os.path.join(other, "node_modules", "z", "i.js"))
        os.makedirs(os.path.join(self.user, "a", "b"))
        self.link(os.path.join(self.user, "a", "b"), self.root, "alias")
        via = self.link(os.path.join(self.root, "alias", "..", "src", "node_modules"), self.consumer, "z")
        self.assertEqual(self.linked(os.path.join(other, "node_modules"), other), [via])
        os.makedirs(os.path.join(self.root, "src", "node_modules"))
        self.assertEqual(self.linked(os.path.join(self.root, "src", "node_modules"),
                                     os.path.join(self.root, "src")), [])

    def test_an_ancestor_inside_the_worktree_counts_one_above_it_does_not(self):
        inside = self.link(self.src, self.consumer, "lib")
        self.assertEqual(self.linked(), [inside])
        os.remove(inside)
        self.link(self.user, self.root, "home", "ws")
        self.assertEqual(self.linked(), [])

    def test_a_dangling_link_into_the_candidate_counts(self):
        link = self.link(os.path.join(self.nm, "gone", "x.js"), self.consumer, "gone")
        self.assertEqual(self.linked(), [link])

    def test_links_inside_the_candidate_or_its_own_worktree_and_prefix_siblings_do_not(self):
        self.link("../a/bin.js", self.nm, ".bin", "a")
        self.link(os.path.join(self.nm, "a"), self.src, "packages", "p", "node_modules", "a")
        self.link(os.path.join(self.src, "node_modules2"), self.consumer, "sibling")
        self.assertEqual(self.linked(), [])

    def test_a_nested_worktree_is_another_consumer(self):
        nested = make_repo(os.path.join(self.src, ".claude", "worktrees", "n"), linked_from=self.src)
        link = self.link(self.nm, nested, "node_modules")
        self.assertEqual(self.linked(), [link])

    def test_a_nested_consumer_deeper_than_discovery_is_still_another_tree(self):
        # find_worktrees stops at DISCOVERY_DEPTH; ownership comes from the inventory's own walk.
        deep = os.path.join(self.src, *[f"d{i}" for i in range(cl.DISCOVERY_DEPTH + 2)], "nested")
        nested = make_repo(deep, linked_from=self.src)
        link = self.link(self.nm, nested, "node_modules")
        age_tree(self.src, 30)
        out = io.StringIO()
        with any_uid(), mock.patch.object(cl.shutil, "which", return_value=None), \
                mock.patch("sys.stdout", out):
            rc = cl.main(["--no-docker", "--deps", "--dry-run", "--deps-days", "3", "--deps-roots", self.root])
        self.assertEqual(rc, 0)
        self.assertIn(f"Not touching {self.nm}: linked from 1 path(s), e.g. {link}.", out.getvalue())

    def test_a_worktrees_own_link_counts_when_another_tree_reaches_its_part(self):
        # other/pkg -> W/packages/p uses W/packages/p/node_modules -> W/node_modules.
        inner = self.link(self.nm, self.src, "packages", "p", "node_modules")
        self.assertEqual(self.linked(), [])                         # W's own link: regenerated with it
        self.link(os.path.join(self.src, "packages", "p"), self.consumer, "pkg")
        self.assertEqual(self.linked(), [inner])

    def test_a_link_loop_terminates_and_counts_where_it_passes(self):
        self.link(os.path.join(self.consumer, "l2"), self.consumer, "l1")
        self.link(os.path.join(self.consumer, "l1"), self.consumer, "l2")
        self.assertEqual(self.linked(), [])
        self.link(os.path.join(self.nm, "loop2"), self.nm, "loop1")
        self.link(os.path.join(self.nm, "loop1"), self.nm, "loop2")
        into = self.link(os.path.join(self.nm, "loop1"), self.consumer, "l3")
        self.assertEqual(self.linked(), [into])

    def test_an_unreadable_dir_makes_the_inventory_incomplete(self):
        bad = os.path.join(self.user, "bad")
        os.makedirs(bad)
        real = cl.os.scandir

        def scandir(arg):
            if isinstance(arg, int) and os.readlink(f"/proc/self/fd/{arg}") == bad:
                raise PermissionError(13, "Permission denied")
            return real(arg)
        with mock.patch.object(cl.os, "scandir", scandir):
            [only] = self.linked()
        self.assertIsInstance(only, cl.Incomplete)
        self.assertEqual(only, f"link inventory incomplete (1 error(s), e.g. {bad}: Permission denied)")

    def test_plan_deps_refuses_linked_dirs_and_keeps_unlinked_siblings(self):
        web = os.path.join(self.src, "web", "node_modules")
        write(os.path.join(web, "b", "i.js"))
        link = self.link(self.nm, self.consumer, "node_modules")
        age_tree(self.src, 30)
        inv = cl.Inventory([self.root], set())

        w = cl.scan_worktree(self.src, (self.now - timedelta(days=14)).timestamp())
        plan, refused = cl.plan_deps([w], 14, self.now, set(), set(), linked=inv.linked)
        self.assertEqual([a.ids for a in plan], [[web]])
        self.assertEqual(refused, [(self.nm, f"linked from 1 path(s), e.g. {link}")])

    def test_an_incomplete_inventory_removes_nothing(self):
        age_tree(self.src, 30)
        inv = cl.Inventory([self.root], set())

        with mock.patch.object(cl, "link_index",
                               return_value=cl.LinkIndex(time.time(), (), (("/x", "EIO"),))):
            w = cl.scan_worktree(self.src, (self.now - timedelta(days=14)).timestamp())
            plan, refused = cl.plan_deps([w], 14, self.now, set(), set(), linked=inv.linked)
        self.assertEqual(plan, [])
        self.assertEqual(refused, [(self.nm, "link inventory incomplete (1 error(s), e.g. /x: EIO)")])

    def test_inventory_roots_do_not_shrink_to_the_deletion_roots(self):
        # disk-guard passes --deps-roots = only the filesystems under pressure.
        home = os.path.join(self.root, "home")
        link = self.link(self.nm, home, "c4", "nm")
        age_tree(self.src, 30)
        out = io.StringIO()
        with any_uid(), mock.patch.object(cl, "LINK_ROOTS", (home,)), \
                mock.patch.object(cl.shutil, "which", return_value=None), mock.patch("sys.stdout", out):
            rc = cl.main(["--no-docker", "--deps", "--dry-run", "--deps-days", "3",
                          "--deps-roots", self.user])
        self.assertEqual(rc, 0)
        self.assertIn(f"Not touching {self.nm}: linked from 1 path(s), e.g. {link}.", out.getvalue())
        self.assertIn("Linked from other trees, not removed: 1 dep dir(s), 0 worktree(s)", out.getvalue())

    def inventory(self, tick=None):
        return cl.Inventory([self.root], set(), monotonic=tick or time.monotonic)

    def test_a_link_made_after_the_scan_is_caught_at_the_removal(self):
        age_tree(self.src, 30)
        clock = [1000.0]
        inv = self.inventory(lambda: clock[0])
        w = cl.scan_worktree(self.src, (self.now - timedelta(days=14)).timestamp())
        plan, _ = cl.plan_deps([w], 14, self.now, set(), set(), linked=inv.linked)
        self.assertEqual([a.ids for a in plan], [[self.nm]])
        link = self.link(self.nm, self.consumer, "node_modules")
        clock[0] += cl.INDEX_MAX_AGE + 1
        with mock.patch("sys.stdout", io.StringIO()):
            failures, skipped = cl.execute(plan, plan, deps_days=14, inventory=inv)
        self.assertEqual((failures, skipped), (0, 1))
        self.assertTrue(os.path.isdir(self.nm))
        self.assertEqual(inv.at_removal, [(self.nm, f"linked from 1 path(s), e.g. {link}")])

    def test_a_process_that_starts_during_the_refresh_stops_the_removal(self):
        # execute() must take its /proc and mount snapshots AFTER the (minutes-long) refresh.
        age_tree(self.src, 30)
        clock = [1000.0]
        inv = self.inventory(lambda: clock[0])
        w = cl.scan_worktree(self.src, (self.now - timedelta(days=14)).timestamp())
        plan, _ = cl.plan_deps([w], 14, self.now, set(), set(), linked=inv.linked)
        clock[0] += cl.INDEX_MAX_AGE + 1
        started = []
        real = cl.link_index

        def walk_while_a_test_run_starts(*a, **kw):
            started.append(self.src)
            return real(*a, **kw)
        with mock.patch.object(cl, "link_index", side_effect=walk_while_a_test_run_starts), \
                mock.patch.object(cl, "busy_paths", side_effect=lambda: set(started)), \
                mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cl.execute(plan, plan, deps_days=14, inventory=inv), (0, 1))
        self.assertTrue(os.path.isdir(self.nm))

    def test_an_index_that_ages_during_the_snapshots_refuses_and_is_never_rebuilt_after_them(self):
        age_tree(self.src, 30)
        clock = [1000.0]
        inv = self.inventory(lambda: clock[0])
        w = cl.scan_worktree(self.src, (self.now - timedelta(days=14)).timestamp())
        plan, _ = cl.plan_deps([w], 14, self.now, set(), set(), linked=inv.linked)
        walks = []

        def slow_snapshot():
            clock[0] += cl.INDEX_MAX_AGE + 1              # /proc and docker took too long
            walks.append(inv.walks)
            return set()
        with mock.patch.object(cl, "busy_paths", side_effect=slow_snapshot), \
                mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cl.execute(plan, plan, deps_days=14, inventory=inv), (0, 1))
        self.assertEqual(inv.walks, walks[-1])                 # no walk after the snapshot
        self.assertTrue(inv.at_removal[0][1].startswith("link inventory aged"))
        self.assertTrue(os.path.isdir(self.nm))

    def test_a_fresh_index_is_reused_within_its_age(self):
        inv = self.inventory()
        with mock.patch.object(cl, "link_index", wraps=cl.link_index) as built:
            inv.linked(self.nm, self.src)
            inv.ready()
            inv.recheck(self.nm, self.src)
        self.assertEqual(built.call_count, 1)

    def test_a_slow_walk_is_aged_from_its_completion_not_its_start(self):
        clock = [1000.0]
        real = cl.link_index

        def slow(*a, **kw):
            clock[0] += cl.INDEX_MAX_AGE + 30              # a cold walk longer than the bound
            return real(*a, **kw)
        inv = self.inventory(lambda: clock[0])
        with mock.patch.object(cl, "link_index", side_effect=slow) as built:
            inv.linked(self.nm, self.src)
            inv.ready()
            self.assertEqual(inv.recheck(self.nm, self.src), [])
        self.assertEqual(built.call_count, 1)

    def test_recheck_never_rebuilds_and_refuses_an_index_that_aged_during_the_checks(self):
        clock = [1000.0]
        inv = self.inventory(lambda: clock[0])
        inv.ready()
        clock[0] += cl.INDEX_MAX_AGE + 1                   # the safety checks took too long
        with mock.patch.object(cl, "link_index") as built:
            [why] = inv.recheck(self.nm, self.src)
        built.assert_not_called()
        self.assertTrue(why.startswith("link inventory aged"))
        self.assertEqual(inv.at_removal, [(self.nm, str(why))])
        self.assertIsNone(inv.failed)

    def test_an_incomplete_refresh_refuses_every_later_removal(self):
        clock = [1000.0]
        inv = self.inventory(lambda: clock[0])
        self.assertEqual(inv.linked(self.nm, self.src), [])
        clock[0] += cl.INDEX_MAX_AGE + 1
        broken = cl.LinkIndex(time.time(), (), ((self.src, "Input/output error"),))
        with mock.patch.object(cl, "link_index", return_value=broken):
            inv.ready()
            [why] = inv.recheck(self.nm, self.src)
        self.assertIsInstance(why, cl.Incomplete)
        clock[0] += cl.INDEX_MAX_AGE + 1                   # a later, healthy walk is not trusted
        inv.ready()
        inv.reset()                                        # nor a new scan of the same run
        self.assertEqual(inv.recheck(self.nm, self.src), [why])
        self.assertEqual(inv.linked(self.nm, self.src), [why])
        self.assertEqual(inv.failed, why)

    def test_a_walk_that_raises_is_an_incomplete_inventory(self):
        real = cl.os.fstat
        calls = [0]

        def fstat(fd):
            calls[0] += 1
            if calls[0] == 3:
                raise OSError(5, "Input/output error")
            return real(fd)
        with mock.patch.object(cl.os, "fstat", fstat):
            index = cl.link_index([self.root])
        self.assertEqual(len(index.errors), 1)
        with mock.patch.object(cl, "link_index", side_effect=OSError(5, "Input/output error")):
            inv = self.inventory()
            [why] = inv.linked(self.nm, self.src)
        self.assertIsInstance(why, cl.Incomplete)
        self.assertEqual(inv.failed, why)

    def test_a_permission_error_resolving_a_link_is_skipped_only_when_not_strict(self):
        self.link(os.path.join(self.root, "private", "x"), self.consumer, "p")
        os.makedirs(os.path.join(self.root, "private"))
        real = cl.os.lstat

        def lstat(path, *a, **kw):
            if path == os.path.join(self.root, "private", "x"):
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **kw)
        with mock.patch.object(cl.os, "lstat", lstat):
            self.assertEqual(cl.link_index([self.root], strict=False).errors, ())
            self.assertEqual(len(cl.link_index([self.root]).errors), 1)

    def test_one_newly_linked_dir_skips_its_whole_deps_action(self):
        web = os.path.join(self.src, "web", "node_modules")
        write(os.path.join(web, "b", "i.js"))
        age_tree(self.src, 30)
        w = cl.scan_worktree(self.src, (self.now - timedelta(days=14)).timestamp())
        plan, _ = cl.plan_deps([w], 14, self.now, set(), set(), linked=self.inventory().linked)
        self.assertEqual([sorted(a.ids) for a in plan], [sorted([self.nm, web])])
        self.link(self.nm, self.consumer, "node_modules")
        fresh, _ = cl.plan_deps([w], 14, self.now, set(), set(), linked=self.inventory().linked)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cl.execute(plan, fresh, deps_days=14), (0, 1))
        self.assertTrue(os.path.isdir(self.nm) and os.path.isdir(web))

    def test_an_incomplete_refresh_after_a_removal_stops_the_rest(self):
        other = make_repo(os.path.join(self.user, "other"))
        other_nm = os.path.join(other, "node_modules")
        write(os.path.join(other_nm, "z", "i.js"))
        age_tree(self.src, 30)
        age_tree(other, 30)
        clock = [1000.0]
        inv = self.inventory(lambda: clock[0])
        ws = [cl.scan_worktree(p, (self.now - timedelta(days=14)).timestamp()) for p in (self.src, other)]
        plan, _ = cl.plan_deps(ws, 14, self.now, set(), set(), linked=inv.linked)
        self.assertEqual(len(plan), 2)
        real_remove = cl.remove_dep_dir

        def remove_then_age(path, ident):
            done = real_remove(path, ident)
            clock[0] += cl.INDEX_MAX_AGE + 1               # the next removal needs a new walk...
            return done
        broken = cl.LinkIndex(time.time(), (), (("/x", "Input/output error"),))
        with mock.patch.object(cl, "remove_dep_dir", side_effect=remove_then_age), \
                mock.patch.object(cl, "link_index", return_value=broken), \
                mock.patch("sys.stdout", io.StringIO()):     # ...and it comes back incomplete
            failures, skipped = cl.execute(plan, plan, deps_days=14, inventory=inv)
        self.assertEqual((failures, skipped), (0, 1))
        self.assertEqual(sorted(os.path.isdir(d) for d in (self.nm, other_nm)), [False, True])
        self.assertIsInstance(inv.failed, cl.Incomplete)
        self.assertEqual(len(inv.at_removal), 1)

    def test_a_run_whose_fresh_scan_needs_no_inventory_still_reports(self):
        age_tree(self.src, 30)
        out, err = io.StringIO(), io.StringIO()

        def confirm(*a):
            write(os.path.join(self.src, "src", "touched.py"))   # active again before the fresh scan
            return True
        with any_uid(), mock.patch.object(cl.shutil, "which", return_value=None), \
                mock.patch.object(cl.os, "geteuid", return_value=0), \
                mock.patch.object(cl, "take_lock", return_value=io.StringIO()), \
                mock.patch.object(cl, "confirm", side_effect=confirm), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = cl.main(["--no-docker", "--deps", "--y", "--deps-days", "3", "--deps-roots", self.root])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertTrue(os.path.isdir(self.nm))
        self.assertIn("Link inventory:", out.getvalue())
        self.assertTrue(out.getvalue().rstrip().splitlines()[-1].startswith("Linked from other trees"))

    def test_a_dir_stepped_out_of_with_dotdot_counts_but_only_for_itself(self):
        write(os.path.join(self.src, "README"))
        web = os.path.join(self.src, "web", "node_modules")
        write(os.path.join(web, "b", "i.js"))
        via = self.link(os.path.join(self.nm, "..", "README"), self.consumer, "readme")
        self.assertEqual(self.linked(), [via])
        self.assertEqual(self.linked(web, self.src), [])

    def test_a_git_hook_is_a_consumer_and_git_objects_are_not_walked(self):
        hook = self.link(os.path.join(self.nm, "a", "bin.js"), self.consumer, ".git", "hooks", "pre-commit")
        self.link(os.path.join(self.nm, "a"), self.consumer, ".git", "objects", "ab", "odd")
        self.assertEqual(self.linked(), [hook])

    def test_forty_links_resolve_and_forty_one_do_not_like_the_kernel(self):
        for n, reaches in ((40, True), (41, False)):
            with self.subTest(n=n):
                chain = os.path.join(self.root, f"chain{n}")
                os.makedirs(chain)
                for i in range(1, n):
                    os.symlink(os.path.join(chain, f"c{i + 1}"), os.path.join(chain, f"c{i}"))
                os.symlink(os.path.join(self.nm, "a"), os.path.join(chain, f"c{n}"))
                self.assertEqual(os.path.exists(os.path.join(chain, "c1")), reaches)   # the kernel
                ends, _, error = cl.traverse(os.path.join(chain, "c1"), os.readlink(os.path.join(chain, "c1")))
                self.assertIsNone(error)
                self.assertEqual(any(cl.under(t, self.nm) for t in ends), reaches)
                _shutil.rmtree(chain)

    def test_lookup_errors_make_the_inventory_incomplete_and_a_vanished_dir_does_not(self):
        self.link(self.nm, self.consumer, "node_modules")
        gone = os.path.join(self.user, "gone")
        os.makedirs(gone)
        real_open, real_readlink = cl.os.open, cl.os.readlink

        def vanish(path, flags, mode=0o777, *, dir_fd=None):
            if dir_fd is not None and path == "gone":
                raise FileNotFoundError(2, "No such file or directory")
            return real_open(path, flags, mode, dir_fd=dir_fd)

        def eio(path, *, dir_fd=None):
            if dir_fd is not None and path == "node_modules":
                raise OSError(5, "Input/output error")
            return real_readlink(path, dir_fd=dir_fd)
        before = len(os.listdir("/proc/self/fd"))
        with mock.patch.object(cl.os, "open", vanish):
            index = cl.link_index([self.root])
        self.assertEqual(index.errors, ())
        with mock.patch.object(cl.os, "readlink", eio):
            index = cl.link_index([self.root])
        self.assertEqual(index.errors, ((os.path.join(self.consumer, "node_modules"), "Input/output error"),))
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)          # no fd left open

    def test_a_dir_swapped_for_a_link_mid_walk_is_recorded_as_the_link(self):
        swap = os.path.join(self.consumer, "swap")
        os.makedirs(swap)
        real_open = cl.os.open

        def swapping(path, flags, mode=0o777, *, dir_fd=None):
            if dir_fd is not None and path == "swap" and os.path.isdir(swap) and not os.path.islink(swap):
                os.rmdir(swap)
                os.symlink(self.nm, swap)
            return real_open(path, flags, mode, dir_fd=dir_fd)
        with mock.patch.object(cl.os, "open", swapping):
            index = cl.link_index([self.root])
        self.assertEqual([l for l, _, _, _ in index.links], [swap])
        self.assertEqual(index.errors, ())

    def test_main_exits_1_on_an_incomplete_inventory(self):
        age_tree(self.src, 30)
        broken = cl.LinkIndex(time.time(), (), (("/x", "Input/output error"),))
        out, err = io.StringIO(), io.StringIO()
        with any_uid(), mock.patch.object(cl, "LINK_ROOTS", ()), \
                mock.patch.object(cl, "link_index", return_value=broken), \
                mock.patch.object(cl.shutil, "which", return_value=None), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = cl.main(["--no-docker", "--deps", "--dry-run", "--deps-days", "3", "--deps-roots", self.user])
        self.assertEqual(rc, 1)
        self.assertIn("Nothing to clean up.", out.getvalue())
        self.assertIn("link inventory incomplete", err.getvalue())


if __name__ == "__main__":
    unittest.main()
