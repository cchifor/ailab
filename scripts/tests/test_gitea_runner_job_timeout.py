"""The act_runner job timeout and everything that must stay above it (ailab#2301).

gitea_runner_job_timeout caps every Gitea Actions job on the runner pools (config.yaml `runner.timeout`). Each
number below is safe only while it exceeds that cap, because each one assumes that no job runs longer:
  - the cleanup's `--filter until=` floor, its critical window and its running-container reap age (role
    defaults and gitea-runner-cleanup.sh's own fallbacks, clamp_win's built-in floor included);
  - the /tmp ages and the stale-workspace age;
  - the leaked-buildx idle threshold (a script default only);
  - the job-boundary reaper's floor, which reads the same value (its fallback must be the role's);
  - cloud-power's drain deadline for the cloud pool: the job timeout + 15 min (ADR 0032, "no drain cap below
    the job timeout");
  - Gitea's own cap on a running task ([actions] ENDLESS_TASK_TIMEOUT), which is at least the timeout.
The timeout itself must fit the longest job the pools run: relay's cluster-e2e-lifecycle, bounded at 250
min, plus its 5-min post-step budget. Every group_vars/host_vars override of these is checked the same way.
Fixture cases prove the checks fail when a value is moved below the timeout.
"""

import pathlib
import re
import unittest

import jinja2
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
ROLE = REPO / "ansible/roles/gitea_runner"
CLEANUP = ROLE / "files/gitea-runner-cleanup.sh"
REAPER = ROLE / "files/gitea-runner-reap.py"
CLOUD_POWER = REPO / "kubernetes/apps/apps/cloud-power"
RUNNER_GROUPS = ("gitea_runners.yml", "cloud_gitea_runners.yml")
# relay .gitea/workflows/ci.yaml cluster-e2e-lifecycle: `timeout-minutes: 250` (stage B step: 240), and the
# post step of .gitea/actions/cluster-e2e-cleanup has a 5-minute budget on act_runner.
LONGEST_JOB_SEC = (250 + 5) * 60
DRAIN_MARGIN_SEC = 15 * 60
UNITS = {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "d": 86400, "w": 604800}


def seconds(v):
    """A whole-unit duration: `4h30m`, `5h`, `2d`, `15min`, or bare seconds."""
    t = str(v).strip()
    if re.fullmatch(r"\d+", t):
        return int(t)
    terms = re.findall(r"(\d+)(min|sec|[smhdw])", t)
    if not terms or "".join(n + u for n, u in terms) != t:
        raise ValueError(f"not a whole-unit duration: {v!r}")
    return sum(int(n) * UNITS[u] for n, u in terms)


def load(path):
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}


def script_default(src, knob):
    found = re.findall(r"\$\{" + knob + r":-([^}]*)\}", src)
    if len(set(found)) != 1:
        raise AssertionError(f"{knob}: expected one fallback in the script, found {found}")
    return found[0]


def effective_vars():
    """(label, vars) for the role defaults, each runner group on top, and each runner's host_vars on top of
    each group (more combinations than the inventory has, which only makes the check stricter)."""
    defaults = load(ROLE / "defaults/main.yml")
    yield "defaults", defaults
    hosts = sorted(f for prefix in ("ci-runner-", "cloud-ci-")      # the cloud runners' host_vars, if any are added
                   for f in (REPO / "ansible/host_vars").glob(f"{prefix}*.yml"))
    for g in RUNNER_GROUPS:
        gv = {**defaults, **load(REPO / "ansible/group_vars" / g)}
        yield g, gv
        for h in hosts:
            yield f"{g} + {h.name}", {**gv, **load(h)}


def problems(v, cleanup_src, reaper_src):
    """Every coupled value at or below the job timeout, as readable strings (empty = all good)."""
    out = []
    t = seconds(v["gitea_runner_job_timeout"])
    if t < LONGEST_JOB_SEC:
        out.append(f"job timeout {t}s is below the longest job's bound + post budget ({LONGEST_JOB_SEC}s)")

    def above(name, value):
        if value <= t:
            out.append(f"{name} = {value}s is not above the job timeout ({t}s)")

    above("gitea_runner_cleanup_min_until_sec", int(v["gitea_runner_cleanup_min_until_sec"]))
    above("gitea_runner_cleanup_reap_age_sec", int(v["gitea_runner_cleanup_reap_age_sec"]))
    # Every window is clamped up to the floor, so none may sit below it either (a clamped window is a value
    # nobody chose): critical is the one the mid-job path uses.
    floor = int(v["gitea_runner_cleanup_min_until_sec"])
    for w in ("routine", "pressure", "critical"):
        s = seconds(v[f"gitea_runner_cleanup_{w}_until"])
        if s < floor:
            out.append(f"gitea_runner_cleanup_{w}_until = {s}s is below the {floor}s floor (it would be clamped)")
    above("gitea_runner_tmp_age", seconds(v["gitea_runner_tmp_age"]))
    for entry in v["gitea_runner_tmp_subdir_ages"]:
        above(f"gitea_runner_tmp_subdir_ages[{entry['path']}]", seconds(entry["age"]))
    # The drain budget (config.yaml shutdown_timeout; the unit's TimeoutStopSec is one minute more): a runner
    # asked to stop lets its in-flight job FINISH only if this is above the job timeout. The cleanup's drain
    # under disk pressure (gitea-runner-cleanup.sh, drain_pending) stops the runner while a job runs.
    above("gitea_runner_shutdown_timeout_min", int(v["gitea_runner_shutdown_timeout_min"]) * 60)
    ws = int(v["gitea_runner_cleanup_ws_prune_age_h"])
    if ws:
        above("gitea_runner_cleanup_ws_prune_age_h", ws * 3600)
    # The script's own fallbacks run whenever the env file is missing or lacks a knob.
    above("cleanup.sh MIN_UNTIL_SEC fallback", int(script_default(cleanup_src, "GITEA_CLEANUP_MIN_UNTIL_SEC")))
    above("cleanup.sh REAP_AGE_SEC fallback", int(script_default(cleanup_src, "GITEA_CLEANUP_REAP_AGE_SEC")))
    above("cleanup.sh CRITICAL_UNTIL fallback", seconds(script_default(cleanup_src, "GITEA_CLEANUP_CRITICAL_UNTIL")))
    above("cleanup.sh BUILDX_LEAK_IDLE_SEC fallback", int(script_default(cleanup_src, "GITEA_CLEANUP_BUILDX_LEAK_IDLE_SEC")))
    builtin = re.findall(r"^\s*floor=(\d+)\s*$", cleanup_src, re.M)
    if len(builtin) != 1:
        out.append(f"clamp_win: expected one built-in `floor=N`, found {builtin}")
    else:
        above("clamp_win built-in floor", int(builtin[0]))
    return out


class JobTimeout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cleanup_src = CLEANUP.read_text(encoding="utf-8")
        cls.reaper_src = REAPER.read_text(encoding="utf-8")
        cls.defaults = load(ROLE / "defaults/main.yml")

    def test_every_coupled_value_is_above_the_timeout(self):
        for label, v in effective_vars():
            with self.subTest(vars=label):
                self.assertEqual(problems(v, self.cleanup_src, self.reaper_src), [])

    def test_act_runner_gets_the_role_value(self):
        tmpl = (ROLE / "templates/config.yaml.j2").read_text(encoding="utf-8")
        runner = tmpl.split("\nrunner:\n", 1)[1].split("\n\n", 1)[0]
        self.assertRegex(runner, r"(?m)^  timeout: \{\{ gitea_runner_job_timeout \}\}$")

    def test_the_reaper_reads_the_same_value(self):
        env = (ROLE / "templates/gitea-runner-reclaim.env.j2").read_text(encoding="utf-8")
        self.assertRegex(env, r"(?m)^GITEA_RUNNER_JOB_TIMEOUT=\{\{ gitea_runner_job_timeout \}\}$")
        fallback = re.findall(r'cfg\("GITEA_RUNNER_JOB_TIMEOUT", "([^"]*)"\)', self.reaper_src)
        self.assertEqual(fallback, [self.defaults["gitea_runner_job_timeout"]])

    def test_the_timeout_is_a_shape_both_parsers_read(self):
        # act_runner reads a Go duration; the reaper reads whole-number unit terms and refuses 0 and > 7 days.
        # The role's assert is evaluated here as Ansible would (regex_findall and the match test are
        # re.findall and re.match there): every inventory value passes it, and what the reaper refuses fails it.
        tasks = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
        task = [t for t in tasks if "gitea_runner_job_timeout" in str(t.get("ansible.builtin.assert", {}).get("that"))]
        self.assertEqual(len(task), 1, "one assert on gitea_runner_job_timeout in tasks/main.yml")
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["regex_findall"] = lambda v, pat: re.findall(pat, str(v))
        env.tests["match"] = lambda v, pat: re.match(pat, v) is not None

        def passes(value):
            ctx = {"gitea_runner_job_timeout": value}
            for k, tmpl in task[0]["vars"].items():   # task vars, in order (the second uses the first)
                ctx[k] = env.from_string(tmpl).render(ctx) if "{{" in tmpl else tmpl
            return all(env.compile_expression(e)(**ctx) for e in task[0]["ansible.builtin.assert"]["that"])

        for label, v in effective_vars():
            with self.subTest(vars=label):
                self.assertTrue(passes(v["gitea_runner_job_timeout"]))
        for good in ("4h30m", "270m", "16200s", "1s", "168h", "167h59m60s"):
            self.assertTrue(passes(good), good)
        for bad in ("4.5h", "16200", "0", "0h", "0m0s", "169h", "168h1s", "4h 30m", "2d", "", 16200):
            self.assertFalse(passes(bad), bad)

    def test_cloud_power_drains_past_the_cloud_pools_timeout(self):
        cloud = {**self.defaults, **load(REPO / "ansible/group_vars/cloud_gitea_runners.yml")}
        need = seconds(cloud["gitea_runner_job_timeout"]) + DRAIN_MARGIN_SEC
        envs = [e for d in yaml.safe_load_all((CLOUD_POWER / "deployment.yaml").read_text(encoding="utf-8"))
                if d and d.get("kind") == "Deployment"
                for c in d["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])
                if e.get("name") == "DRAIN_MAX_SEC"]
        self.assertEqual(len(envs), 1, "one DRAIN_MAX_SEC in the cloud-power Deployment")
        self.assertGreaterEqual(int(envs[0]["value"]), need, "deployment.yaml DRAIN_MAX_SEC")
        app = (CLOUD_POWER / "app.py").read_text(encoding="utf-8")
        fallback = re.findall(r'os\.environ\.get\("DRAIN_MAX_SEC", "(\d+)"\)', app)
        self.assertEqual(len(fallback), 1)
        self.assertGreaterEqual(int(fallback[0]), need, "app.py DRAIN_MAX_SEC fallback")

    def test_gitea_lets_a_task_run_as_long_as_the_runners_do(self):
        # Gitea fails a task running longer than [actions] ENDLESS_TASK_TIMEOUT (default 3h), whatever the
        # runner allows: below the job timeout it is the real cap.
        docs = yaml.safe_load_all((REPO / "kubernetes/apps/apps/gitea/gitea.yaml").read_text(encoding="utf-8"))
        hr = [d for d in docs if d and d.get("kind") == "HelmRelease"]
        self.assertEqual(len(hr), 1)
        endless = hr[0]["spec"]["values"]["gitea"]["config"]["actions"].get("ENDLESS_TASK_TIMEOUT", "3h")
        longest = max(seconds(v["gitea_runner_job_timeout"]) for _, v in effective_vars())
        self.assertGreaterEqual(seconds(endless), longest, "ENDLESS_TASK_TIMEOUT vs gitea_runner_job_timeout")


    def test_a_restart_does_not_block_the_converge_on_a_drain(self):
        # A restart now drains the running job for up to the job timeout; a blocking handler would hold the
        # whole play for hours on a busy runner.
        handlers = load(ROLE / "handlers/main.yml")
        restart = [h for h in handlers if h.get("name") == "Restart gitea-act-runner"]
        self.assertEqual(len(restart), 1)
        self.assertIs(restart[0]["ansible.builtin.systemd"].get("no_block"), True)


    def test_the_cleanup_keeps_ticking_while_the_runner_drains(self):
        # systemd orders a unit's stop before the start of any unit ordered After= it, so with that ordering every
        # cleanup tick would wait out a drain of up to the job timeout: a frozen beacon (CIRunnerCleanupStale), no
        # drain-age signal and no critical backstop for a stop the cleanup did not ask for.
        unit = (ROLE / "templates/gitea-runner-cleanup.service.j2").read_text(encoding="utf-8")
        self.assertNotRegex(unit, r"(?m)^(After|Before|Requires|BindsTo)=.*gitea_runner_service")


class Fixtures(unittest.TestCase):
    """The checks fail when they should: each mutation moves one coupled value to or below the timeout."""

    @classmethod
    def setUpClass(cls):
        cls.cleanup_src = CLEANUP.read_text(encoding="utf-8")
        cls.reaper_src = REAPER.read_text(encoding="utf-8")
        cls.base = load(ROLE / "defaults/main.yml")

    def check(self, over=None, cleanup_src=None):
        return problems({**self.base, **(over or {})}, cleanup_src or self.cleanup_src, self.reaper_src)

    def test_the_real_values_pass(self):
        self.assertEqual(self.check(), [])

    def test_a_timeout_raised_past_a_coupled_value_fails(self):
        self.assertTrue(any("min_until_sec" in p for p in self.check({"gitea_runner_job_timeout": "5h"})))
        self.assertTrue(any("reap_age_sec" in p for p in self.check({"gitea_runner_job_timeout": "5h"})))

    def test_a_timeout_below_the_longest_job_fails(self):
        self.assertTrue(any("longest job" in p for p in self.check({"gitea_runner_job_timeout": "3h"})))

    def test_each_value_moved_to_the_timeout_fails(self):
        t = seconds(self.base["gitea_runner_job_timeout"])
        for over in ({"gitea_runner_cleanup_min_until_sec": t}, {"gitea_runner_cleanup_reap_age_sec": t},
                     {"gitea_runner_tmp_age": "4h"}, {"gitea_runner_cleanup_ws_prune_age_h": 4},
                     {"gitea_runner_tmp_subdir_ages": [{"path": "/tmp/x", "age": "4h"}]},
                     {"gitea_runner_cleanup_critical_until": "4h"}, {"gitea_runner_shutdown_timeout_min": 10}):
            with self.subTest(over=over):
                self.assertNotEqual(self.check(over), [])

    def test_a_script_fallback_at_the_old_values_fails(self):
        for a, b in (('${GITEA_CLEANUP_MIN_UNTIL_SEC:-18000}', '${GITEA_CLEANUP_MIN_UNTIL_SEC:-14400}'),
                     ('${GITEA_CLEANUP_REAP_AGE_SEC:-18000}', '${GITEA_CLEANUP_REAP_AGE_SEC:-14400}'),
                     ('${GITEA_CLEANUP_CRITICAL_UNTIL:-5h}', '${GITEA_CLEANUP_CRITICAL_UNTIL:-4h}'),
                     ("    floor=18000\n", "    floor=14400\n")):
            with self.subTest(fallback=b):
                self.assertEqual(self.cleanup_src.count(a), 1, a)
                self.assertNotEqual(self.check(cleanup_src=self.cleanup_src.replace(a, b)), [])

    def test_durations(self):
        for s, n in (("4h30m", 16200), ("270m", 16200), ("5h", 18000), ("2d", 172800), ("15min", 900), ("60", 60)):
            self.assertEqual(seconds(s), n, s)
        for s in ("4.5h", "", "4h 30m"):
            with self.assertRaises(ValueError, msg=s):
                seconds(s)


if __name__ == "__main__":
    unittest.main()
