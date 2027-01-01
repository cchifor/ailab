#!/usr/bin/env python3
"""Unit tests for kubernetes/apps/apps/ci-rerun-watchdog/app.py.

No network: the Gitea API is a transport-level fake (so the REAL pagination and status handling
run under test) and the state ConfigMap is an in-memory store with resourceVersion semantics.
Run:

    python -m unittest discover -s scripts/tests -p "test_*.py"
"""
import importlib.util
import io
import json
import logging
import pathlib
import re
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timezone

_MOD_PATH = pathlib.Path(__file__).resolve().parents[2] / "kubernetes" / "apps" / "apps" / "ci-rerun-watchdog" / "app.py"
_spec = importlib.util.spec_from_file_location("ci_rerun_watchdog", _MOD_PATH)
app = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(app)  # must NOT perform any I/O at import time
app.log.addHandler(logging.NullHandler())  # keep decision lines out of the test output

NOW = 1_800_000_000.0
LOST_AT = NOW - 900  # the cloud runner was seen flipping offline 15 min before this scan
REPO = "cchifor/ailab"
CLOUD_LOST, CLOUD_UP, AILAB = 10, 11, 1  # runner ids
WF = ".gitea/workflows/ci.yaml"


def ts(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mk_run(rid, sha="s1", event="pull_request", branch="", conclusion="failure",
           status="completed", completed=NOW - 300, path=WF):
    return {"id": rid, "path": path, "event": event, "head_sha": sha, "head_branch": branch,
            "status": status, "conclusion": conclusion, "completed_at": ts(completed),
            "started_at": ts(completed - 60), "run_attempt": 1, "display_title": "t"}


def mk_job(jid, run_id, runner_id, conclusion="failure", completed=NOW - 300, status="completed"):
    return {"id": jid, "run_id": run_id, "name": "job", "runner_id": runner_id,
            "runner_name": {CLOUD_LOST: "cloud-ci-1", CLOUD_UP: "cloud-ci-2", AILAB: "ci-runner-1"}.get(runner_id, ""),
            "status": status, "conclusion": conclusion, "completed_at": ts(completed)}


def mk_runner(rid, name, status):
    return {"id": rid, "name": name, "status": status, "busy": False, "labels": ["self-hosted-hv"]}


class Seq:
    def __init__(self):
        self.n = 0

    def next(self):
        self.n += 1
        return self.n


class FakeGitea:
    """Answers the endpoints app.GiteaApi uses, paginated like Gitea (page/limit, total_count or
    X-Total-Count). `fail[(method, path_regex, page)]` injects an exception or an HTTP status."""

    def __init__(self, seq):
        self.seq = seq
        self.runners = [mk_runner(CLOUD_LOST, "cloud-ci-1", "offline"),
                        mk_runner(CLOUD_UP, "cloud-ci-2", "idle"),
                        mk_runner(AILAB, "ci-runner-1", "idle")]
        self.org_repos = [{"full_name": REPO, "has_actions": True},
                          {"full_name": "cchifor/unlisted", "has_actions": True},
                          {"full_name": "cchifor/no-actions", "has_actions": False}]
        self.runs = {REPO: []}
        self.jobs = {}
        self.org_jobs = {"queued": [], "in_progress": []}  # GET /orgs/{org}/actions/jobs?status=
        self.pulls = {REPO: []}
        self.branches = {REPO: {}}
        self.post_responses = {}
        self.posts = []
        self.fail = {}
        self.calls = []
        self.total_override = None  # lie about total_count (incomplete-pagination test)
        self.repo_info = {}  # GET /repos/{repo}
        self.workflow_runs = {}  # GET /repos/{repo}/actions/workflows/{file}/runs, by (repo, file)

    def __call__(self, method, path, params=None, body=None, timeout=None):
        params = dict(params or {})
        self.calls.append((method, path, params))
        for (m, rx, page), fail in self.fail.items():
            if m == method and re.search(rx, path) and (page is None or page == params.get("page")):
                if isinstance(fail, Exception):
                    raise fail
                return fail, {}, b""
        if method == "POST":
            m = re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/runs/(\d+)/rerun-failed-jobs", path)
            repo, run_id = m.group(1), int(m.group(2))
            self.posts.append((self.seq.next(), repo, run_id))
            resp = self.post_responses.get((repo, run_id), 201)
            if resp == "timeout":
                raise app.TransportError("timed out")
            return resp, {}, b""
        page, limit = int(params.get("page", 1)), int(params.get("limit", 50))
        m = re.fullmatch(r"/orgs/([^/]+)/actions/runners", path)
        if m:
            return self._page(self.runners, "runners", page, limit)
        m = re.fullmatch(r"/orgs/([^/]+)/repos", path)
        if m:
            return self._page(self.org_repos, None, page, limit)
        m = re.fullmatch(r"/orgs/([^/]+)/actions/jobs", path)
        if m:
            return self._page(self.org_jobs.get(params.get("status"), []), "jobs", page, limit)
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/runs", path)
        if m:
            runs = sorted(self.runs.get(m.group(1), []), key=lambda r: -r.get("id", 0) if isinstance(r, dict) else 0)
            if params.get("status") == "failure":
                runs = [r for r in runs if not isinstance(r, dict) or (r.get("status") == "completed" and r.get("conclusion") == "failure")]
            if params.get("head_sha"):
                runs = [r for r in runs if isinstance(r, dict) and r.get("head_sha") == params["head_sha"]]
            return self._page(runs, "workflow_runs", page, limit)
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/runs/(\d+)/jobs", path)
        if m:
            return self._page(self.jobs.get((m.group(1), int(m.group(2))), []), "jobs", page, limit)
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/workflows/([^/]+)/runs", path)
        if m:
            key = (m.group(1), urllib.parse.unquote(m.group(2)))
            if key not in self.workflow_runs:
                return 404, {}, b'{"message":"workflow not found"}'
            runs = sorted(self.workflow_runs[key], key=lambda r: -r.get("id", 0) if isinstance(r, dict) else 0)
            if params.get("event"):
                runs = [r for r in runs if isinstance(r, dict) and r.get("event") == params["event"]]
            if params.get("branch"):
                runs = [r for r in runs if isinstance(r, dict) and r.get("head_branch") == params["branch"]]
            return self._page(runs, "workflow_runs", page, limit)
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)", path)
        if m:
            info = self.repo_info.get(m.group(1))
            if info is None:
                return 404, {}, b""
            return 200, {}, json.dumps(dict(info, full_name=m.group(1))).encode()
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/pulls", path)
        if m:
            prs = [p for p in self.pulls.get(m.group(1), []) if p.get("state", "open") == params.get("state", "open")]
            return self._page(prs, None, page, limit)
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/branches/(.+)", path)
        if m:
            sha = self.branches.get(m.group(1), {}).get(urllib.parse.unquote(m.group(2)))
            if sha is None:
                return 404, {}, b'{"message":"branch does not exist"}'
            return 200, {}, json.dumps({"name": m.group(2), "commit": {"id": sha}}).encode()
        return 404, {}, b""

    def _page(self, items, key, page, limit):
        chunk = items[(page - 1) * limit: page * limit]
        total = len(items) if self.total_override is None else self.total_override
        if key is None:
            return 200, {"X-Total-Count": str(total)}, json.dumps(chunk).encode()
        return 200, {}, json.dumps({key: chunk, "total_count": total}).encode()


class FakeState:
    """The state store: read() -> (data, rv); write(data, rv) -> rv, 409 on a stale rv."""

    def __init__(self, seq):
        self.seq = seq
        self.data = None
        self.rv = None
        self.writes = []
        self.conflicts_to_inject = 0
        self.errors_to_inject = 0

    def read(self):
        return (dict(self.data), self.rv) if self.data is not None else (None, None)

    def write(self, data, rv):
        if self.errors_to_inject:
            self.errors_to_inject -= 1
            raise app.StateError("injected write failure")
        if self.conflicts_to_inject:
            self.conflicts_to_inject -= 1
            raise app.StateConflict("injected 409")
        if rv != self.rv:
            raise app.StateConflict("stale resourceVersion")
        self.data = {k: str(v) for k, v in data.items()}
        self.rv = str(int(self.rv or 0) + 1)
        self.writes.append((self.seq.next(), dict(self.data)))
        return self.rv

    def ledger(self, name):
        return json.loads((self.data or {}).get(name, "[]"))

    def seed(self, runner_seen=None, live=None, shadow=None, **extra):
        self.data = {"runner_seen": json.dumps(runner_seen or {}), "live": json.dumps(live or []),
                     "shadow": json.dumps(shadow or [])}
        self.data.update(extra)
        self.rv = "1"


def seen_lost(lost_at=LOST_AT):
    """runner_seen as persisted after an earlier scan watched cloud-ci-1 go offline."""
    return {
        str(CLOUD_LOST): {"name": "cloud-ci-1", "status": "offline", "last_online_ts": lost_at - 60,
                          "last_offline_ts": lost_at, "lost_at": lost_at},
        str(CLOUD_UP): {"name": "cloud-ci-2", "status": "idle", "last_online_ts": NOW - 60},
        str(AILAB): {"name": "ci-runner-1", "status": "idle", "last_online_ts": NOW - 60},
    }


def entry(repo, run_id, reserved_at, outcome="confirmed", **extra):
    e = {"repo": repo, "run_id": run_id, "sha": "old", "path": WF, "event": "pull_request",
         "ref": {"kind": "pr", "number": 1, "head_sha": "old"}, "reserved_at": reserved_at,
         "updated_at": reserved_at, "outcome": outcome, "attempts": 1}
    e.update(extra)
    if "posts" not in e:  # a posted entry carries one durable timestamp per attempt
        e["posts"] = [reserved_at] * int(e["attempts"] or 0) if outcome != "would_rerun" else []
    return e


class Base(unittest.TestCase):
    def setUp(self):
        self.seq = Seq()
        self.gitea = FakeGitea(self.seq)
        self.store = FakeState(self.seq)
        self.store.seed(runner_seen=seen_lost())
        self.metrics = app.Metrics()
        self.api = app.GiteaApi(self.gitea, page_limit=10, max_pages=50)
        app._LOGGED_SKIPS.clear()

    def cfg(self, **over):
        base = dict(dry_run=False, repos=[REPO], gitea_token="x", lookback_seconds=7200)
        base.update(over)
        return app.Config(**base)

    def candidate_pr_run(self, rid=100, sha="s1", pr=7, completed=NOW - 300):
        """A PR run that satisfies every gate: failed on the lost cloud runner after the loss,
        its PR open at that sha, no siblings."""
        self.gitea.runs[REPO].append(mk_run(rid, sha=sha, completed=completed))
        self.gitea.jobs[(REPO, rid)] = [mk_job(rid * 10, rid, CLOUD_LOST, completed=completed)]
        self.gitea.pulls[REPO].append({"number": pr, "head": {"sha": sha, "ref": "feat/x"}, "state": "open"})

    def scan(self, cfg=None, now=NOW):
        return app.scan(self.api, self.store, cfg or self.cfg(), now=now, metrics=self.metrics)

    def assertNoPosts(self):
        self.assertEqual(self.gitea.posts, [])

    def posted_ids(self):
        return [p[2] for p in self.gitea.posts]


# --- G6: the current-head gate ------------------------------------------------------------------
class HeadGate(Base):
    def test_pr_run_resolved_via_pr_api(self):
        self.candidate_pr_run()
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertEqual(self.posted_ids(), [100])
        live = self.store.ledger("live")
        self.assertEqual([(e["run_id"], e["outcome"], e["ref"]["number"]) for e in live], [(100, "confirmed", 7)])
        self.assertEqual(self.metrics.get("reruns_total", {"repo": REPO, "mode": "live"}), 1)
        self.assertEqual(self.metrics.get("candidates", {"repo": REPO}), 1)
        self.assertEqual(self.metrics.get("last_scan_timestamp_seconds"), NOW)

    def test_pr_closed(self):
        self.candidate_pr_run()
        self.gitea.pulls[REPO] = []  # closed (or merged): the PR API no longer lists it
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"pr_not_open": 1})
        self.assertEqual(self.store.ledger("live"), [])

    def test_pr_run_superseded_by_newer_sha_on_same_pr(self):
        self.candidate_pr_run()
        self.gitea.pulls[REPO][0]["head"]["sha"] = "s2"  # a newer push moved the PR head
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"pr_not_open": 1})

    def _push_run(self, rid=200, sha="m1", branch="main"):
        self.gitea.runs[REPO].append(mk_run(rid, sha=sha, event="push", branch=branch))
        self.gitea.jobs[(REPO, rid)] = [mk_job(rid * 10, rid, CLOUD_LOST)]

    def test_push_run_at_branch_tip_is_rerun(self):
        self._push_run()
        self.gitea.branches[REPO]["main"] = "m1"
        self.scan()
        self.assertEqual(self.posted_ids(), [200])
        self.assertEqual(self.store.ledger("live")[0]["ref"], {"kind": "branch", "name": "main", "head_sha": "m1"})

    def test_branch_moved(self):
        self._push_run()
        self.gitea.branches[REPO]["main"] = "m2"
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"branch_moved": 1})

    def test_branch_gone(self):
        self._push_run()
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"branch_gone": 1})

    def test_branch_name_with_slash_is_url_encoded(self):
        self._push_run(branch="feat/x")
        self.gitea.branches[REPO]["feat/x"] = "m1"
        self.scan()
        self.assertEqual(self.posted_ids(), [200])
        self.assertTrue(any(p == "/repos/%s/branches/feat%%2Fx" % REPO for _m, p, _q in self.gitea.calls))

    def test_push_run_without_head_branch_is_skipped(self):
        self._push_run(branch="")  # AGit / detached: nothing to be current against
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"no_ref": 1})


# --- G7: the concurrency-group gate ------------------------------------------------------------
class SiblingGate(Base):
    def test_superseded_by_newer_run_same_path(self):
        self.candidate_pr_run()
        self.gitea.runs[REPO].append(mk_run(101, conclusion="success"))  # same sha, same path, newer
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"superseded": 1})

    def test_non_terminal_sibling(self):
        self.candidate_pr_run()
        for status in ("in_progress", "queued", "waiting", "pending", "requested", "weird-new-status"):
            self.gitea.runs[REPO] = [r for r in self.gitea.runs[REPO] if r["id"] != 99]
            self.gitea.runs[REPO].append(mk_run(99, conclusion="", status=status))  # OLDER id, still live
            s = self.scan()
            self.assertNoPosts()
            self.assertEqual(s["skipped"], {"sibling_live": 1}, status)

    def test_push_run_of_same_sha_is_not_a_pr_sibling(self):
        # on: [push, pull_request] produces two runs of one workflow for one sha, in DIFFERENT
        # concurrency groups (refs/heads/x vs refs/pull/N/*). The push twin must not block.
        self.candidate_pr_run()
        self.gitea.runs[REPO].append(mk_run(101, event="push", branch="feat/x", conclusion="", status="in_progress"))
        self.scan()
        self.assertEqual(self.posted_ids(), [100])

    def test_other_workflow_is_not_a_sibling(self):
        self.candidate_pr_run()
        self.gitea.runs[REPO].append(mk_run(101, conclusion="", status="in_progress", path=".gitea/workflows/other.yaml"))
        self.scan()
        self.assertEqual(self.posted_ids(), [100])


# --- G1-G5: the pure gates ----------------------------------------------------------------------
class PureGates(Base):
    def ctx(self, **over):
        state = app.State(self.store)
        state.load()
        kw = dict(now=NOW, cfg=self.cfg(**over), cloud={CLOUD_LOST: "cloud-ci-1", CLOUD_UP: "cloud-ci-2"},
                  runner_seen=state.runner_seen, tombstones=state.tombstones(), repo=REPO)
        return app.Ctx(**kw)

    def test_run_level_cancelled_never_selected(self):
        run = mk_run(100, conclusion="cancelled")
        jobs = [mk_job(1, 100, CLOUD_LOST, conclusion="cancelled")]  # even with a lost-cloud job
        self.assertEqual(app.classify(run, jobs, self.ctx()), ("skip", "run_cancelled"))
        self.assertEqual(app.pre_classify(run, self.ctx()), ("skip", "run_cancelled"))

    def test_live_or_non_failure_run_skipped(self):
        self.assertEqual(app.classify(mk_run(100, status="in_progress", conclusion=""), [], self.ctx()), ("skip", "run_live"))
        self.assertEqual(app.classify(mk_run(100, conclusion="success"), [], self.ctx()), ("skip", "not_failure"))

    def test_outside_lookback(self):
        run = mk_run(100, completed=NOW - 7201)
        self.assertEqual(app.classify(run, [mk_job(1, 100, CLOUD_LOST)], self.ctx()), ("skip", "outside_lookback"))
        run = mk_run(100, completed=NOW - 7199)
        self.assertEqual(app.classify(run, [mk_job(1, 100, CLOUD_LOST)], self.ctx())[0], "candidate")

    def test_unset_completed_at_skipped(self):
        run = mk_run(100)
        run["completed_at"] = "0001-01-01T00:00:00Z"
        self.assertEqual(app.classify(run, [mk_job(1, 100, CLOUD_LOST)], self.ctx()), ("skip", "completed_at_unset"))

    def test_unrelated_cancelled_job_blocks_the_run(self):
        jobs = [mk_job(1, 100, CLOUD_LOST), mk_job(2, 100, AILAB, conclusion="cancelled")]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "job_not_cloud"))
        jobs = [mk_job(1, 100, CLOUD_LOST), mk_job(2, 100, CLOUD_UP, conclusion="cancelled")]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "runner_not_lost"))

    def test_mixed_ci_runner_failure(self):
        jobs = [mk_job(1, 100, CLOUD_LOST), mk_job(2, 100, AILAB)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "job_not_cloud"))

    def test_successful_and_skipped_jobs_do_not_matter(self):
        jobs = [mk_job(1, 100, CLOUD_LOST), mk_job(2, 100, AILAB, conclusion="success"),
                mk_job(3, 100, 0, conclusion="skipped")]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("candidate", "lost_cloud_jobs"))

    def test_no_failed_jobs(self):
        self.assertEqual(app.classify(mk_run(100), [mk_job(1, 100, CLOUD_LOST, conclusion="success")], self.ctx()),
                         ("skip", "no_failed_jobs"))
        self.assertEqual(app.classify(mk_run(100), None, self.ctx()), ("skip", "jobs_unavailable"))

    def test_runner_online(self):
        jobs = [mk_job(1, 100, CLOUD_UP)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "runner_not_lost"))

    def test_runner_back_online_keeps_the_loss_and_still_correlates(self):
        # Lost 15 min ago, back now; the job was reaped 10 min after the loss - inside the reap
        # window, so it is ours even though the runner is up again.
        self.gitea.runners[0]["status"] = "idle"
        self.candidate_pr_run()
        s = self.scan()
        self.assertEqual(self.posted_ids(), [100], s["skipped"])
        seen = json.loads(self.store.data["runner_seen"])[str(CLOUD_LOST)]
        self.assertEqual(seen["lost_at"], LOST_AT)
        self.assertEqual(seen["status"], "idle")

    def test_crash_restart_then_reap_is_a_candidate(self):
        # VM crashed 8 min ago, restarted since (idle now); Gitea reaps the orphaned job now.
        self.store.seed(runner_seen=seen_lost(lost_at=NOW - 480))
        self.gitea.runners[0]["status"] = "idle"
        self.candidate_pr_run(completed=NOW)
        self.scan()
        self.assertEqual(self.posted_ids(), [100])

    def test_old_loss_does_not_excuse_a_failure_now(self):
        # Lost 3 h ago, back since, a job FAILS now: outside the reap window -> genuine.
        self.store.seed(runner_seen=seen_lost(lost_at=NOW - 3 * 3600))
        self.gitea.runners[0]["status"] = "idle"
        self.candidate_pr_run(completed=NOW)
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"loss_uncorrelated": 1})

    def test_losses_history_is_kept_and_bounded(self):
        self.store.seed(runner_seen={})
        for i in range(8):  # flap 8 times: online, offline, online, ...
            self.gitea.runners[0]["status"] = "idle"
            self.scan(now=NOW - 2000 + i * 200)
            self.gitea.runners[0]["status"] = "offline"
            self.scan(now=NOW - 1900 + i * 200)
        seen = json.loads(self.store.data["runner_seen"])[str(CLOUD_LOST)]
        self.assertEqual(len(seen["losses"]), app.MAX_LOSSES_KEPT)
        self.assertEqual(seen["lost_at"], seen["losses"][-1])
        # A job reaped after the FIRST kept loss still correlates via the history.
        self.gitea.runners[0]["status"] = "idle"
        first_kept = seen["losses"][0]
        self.candidate_pr_run(completed=first_kept + 600)
        self.scan(now=NOW)
        self.assertEqual(self.posted_ids(), [100])

    def test_runner_never_observed(self):
        self.store.seed(runner_seen={})  # first scan ever: cloud-ci-1 is offline, but we never saw it online
        self.candidate_pr_run()
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"runner_not_lost": 1})
        self.assertNotIn("lost_at", json.loads(self.store.data["runner_seen"])[str(CLOUD_LOST)])

    def test_runner_flip_is_stamped_and_correlates_next_scan(self):
        # Scan 1: online. Scan 2: offline -> lost_at. Scan 3: the reap landed -> candidate.
        self.store.seed(runner_seen={})
        self.gitea.runners[0]["status"] = "idle"
        self.scan(now=NOW - 1200)
        self.gitea.runners[0]["status"] = "offline"
        self.scan(now=NOW - 900)
        self.assertEqual(json.loads(self.store.data["runner_seen"])[str(CLOUD_LOST)]["lost_at"], NOW - 900)
        self.candidate_pr_run()  # job completed at NOW-300 = lost_at + 10 min
        self.scan(now=NOW)
        self.assertEqual(self.posted_ids(), [100])

    def test_hours_old_genuine_failure_then_shutdown(self):
        # Failed at 18:00 on a cloud runner; the cloud went to bed at 21:00. Not ours.
        jobs = [mk_job(1, 100, CLOUD_LOST, completed=LOST_AT - 3 * 3600)]
        run = mk_run(100, completed=LOST_AT - 3 * 3600)
        self.assertEqual(app.classify(run, jobs, self.ctx(lookback_seconds=6 * 3600)), ("skip", "loss_uncorrelated"))

    def test_genuine_failure_just_before_the_power_off_is_skipped(self):
        # Failed 2 min before the nightly shutdown took the runner: the pre-loss allowance is
        # for the drain CANCEL only; a FAILED job never ends before its loss because of it.
        jobs = [mk_job(1, 100, CLOUD_LOST, completed=LOST_AT - 120)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "loss_uncorrelated"))
        jobs = [mk_job(1, 100, CLOUD_LOST, completed=LOST_AT - 1)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "loss_uncorrelated"))
        jobs = [mk_job(1, 100, CLOUD_LOST, completed=LOST_AT)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("candidate", "lost_cloud_jobs"))

    def test_reap_window_upper_bound(self):
        jobs = [mk_job(1, 100, CLOUD_LOST, completed=LOST_AT + 1200)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("candidate", "lost_cloud_jobs"))
        jobs = [mk_job(1, 100, CLOUD_LOST, completed=LOST_AT + 1201)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "loss_uncorrelated"))

    def test_zombie_reap_timing(self):
        jobs = [mk_job(1, 100, CLOUD_LOST, completed=LOST_AT + 600)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("candidate", "lost_cloud_jobs"))

    def test_drain_cancel_timing(self):
        jobs = [mk_job(1, 100, CLOUD_LOST, conclusion="cancelled", completed=LOST_AT - 60)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("candidate", "lost_cloud_jobs"))
        jobs = [mk_job(1, 100, CLOUD_LOST, conclusion="cancelled", completed=LOST_AT - 181)]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "loss_uncorrelated"))

    def test_job_completed_at_unset(self):
        job = mk_job(1, 100, CLOUD_LOST)
        job["completed_at"] = "0001-01-01T00:00:00Z"
        self.assertEqual(app.classify(mk_run(100), [job], self.ctx()), ("skip", "job_completed_at_unset"))

    def test_unknown_runner_id(self):
        for rid in (0, 999, None, "10"):
            jobs = [mk_job(1, 100, CLOUD_LOST), {"id": 2, "runner_id": rid, "conclusion": "failure",
                                                 "status": "completed", "completed_at": ts(NOW - 300)}]
            self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "job_not_cloud"), rid)

    def test_cloud_set_comes_from_the_full_runners_list(self):
        # A runner named cloud-ci-9 that is NOT in the org list is unknown, never eligible.
        self.candidate_pr_run()
        self.gitea.jobs[(REPO, 100)] = [mk_job(1000, 100, 99)]
        self.store.seed(runner_seen=dict(seen_lost(), **{"99": {"name": "cloud-ci-9", "status": "offline", "lost_at": LOST_AT}}))
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"job_not_cloud": 1})

    def test_live_job_in_a_done_run_blocks(self):
        jobs = [mk_job(1, 100, CLOUD_LOST), mk_job(2, 100, CLOUD_LOST, conclusion="", status="in_progress")]
        self.assertEqual(app.classify(mk_run(100), jobs, self.ctx()), ("skip", "job_live"))


# --- pagination ----------------------------------------------------------------------------------
class Pagination(Base):
    def test_page_two_failure_found(self):
        # 12 recent failures on ailab runners fill page one (limit 10); the lost-cloud run has
        # the lowest id and lands on page two.
        for i in range(12):
            rid = 500 + i
            self.gitea.runs[REPO].append(mk_run(rid, sha="f%d" % i))
            self.gitea.jobs[(REPO, rid)] = [mk_job(rid * 10, rid, AILAB)]
        self.candidate_pr_run(rid=100)
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertEqual(self.posted_ids(), [100])
        self.assertEqual(s["skipped"], {"job_not_cloud": 12})

    def test_malformed_run_in_the_list_is_skipped_cleanly(self):
        self.gitea.runs[REPO].append("not-a-run")
        self.gitea.runs[REPO].append({"path": WF, "status": "completed", "conclusion": "failure"})  # no id
        self.candidate_pr_run()
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertEqual(s["skipped"], {"malformed_run": 2})
        self.assertEqual(self.posted_ids(), [100])

    def test_runs_walk_stops_at_the_lookback(self):
        for i in range(30):
            rid = 500 + i
            self.gitea.runs[REPO].append(mk_run(rid, sha="f%d" % i, completed=NOW - 8000))  # all older than 2h
            self.gitea.jobs[(REPO, rid)] = [mk_job(rid * 10, rid, AILAB)]
        s = self.scan()
        self.assertTrue(s["ok"])
        pages = [q.get("page") for m, p, q in self.gitea.calls if p.endswith("/actions/runs") and q.get("status") == "failure"]
        self.assertEqual(pages, [1])  # the whole first page ended before the cutoff
        self.assertEqual(s["skipped"], {"outside_lookback": 10})

    def test_jobs_page_two_error_means_zero_reruns(self):
        self.candidate_pr_run()
        self.gitea.jobs[(REPO, 100)] = [mk_job(1000 + i, 100, CLOUD_LOST) for i in range(12)]
        self.gitea.fail[("GET", r"/runs/100/jobs$", 2)] = 502
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertNoPosts()
        self.assertEqual(self.metrics.get("errors_total", {"stage": "jobs"}), 1)
        self.assertEqual(self.metrics.get("last_scan_timestamp_seconds"), 0)  # never set on a failed scan
        self.assertEqual(self.store.ledger("live"), [])

    def test_incomplete_pagination_is_an_error(self):
        # The server's total_count says 12 but the pages carry 10: refuse the set.
        self.candidate_pr_run()
        self.gitea.jobs[(REPO, 100)] = [mk_job(1000 + i, 100, CLOUD_LOST) for i in range(10)]
        self.gitea.total_override = 12
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertNoPosts()
        self.assertIn("incomplete pagination", s["errors"][0])

    def test_runners_list_error_aborts_before_anything(self):
        self.candidate_pr_run()
        self.gitea.fail[("GET", r"/actions/runners$", None)] = app.TransportError("connection refused")
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertNoPosts()
        self.assertEqual(self.metrics.get("errors_total", {"stage": "runners"}), 1)
        self.assertEqual(self.store.writes, [])

    def test_org_repos_paginated_and_unlisted_counted(self):
        self.gitea.org_repos += [{"full_name": "cchifor/x%d" % i, "has_actions": True} for i in range(15)]
        s = self.scan()
        self.assertTrue(s["ok"])
        self.assertEqual(self.metrics.get("unlisted_repos"), 16)
        self.assertIn("cchifor/unlisted", s["unlisted_repos"])
        self.assertNotIn("cchifor/no-actions", s["unlisted_repos"])

    def test_archived_repos_are_never_unlisted(self):
        self.gitea.org_repos.append({"full_name": "cchifor/agentforge", "has_actions": True, "archived": True})
        s = self.scan()
        self.assertTrue(s["ok"])
        self.assertEqual(self.metrics.get("unlisted_repos"), 1)
        self.assertNotIn("cchifor/agentforge", s["unlisted_repos"])

    def test_pulls_page_two_found(self):
        self.candidate_pr_run(pr=7)
        self.gitea.pulls[REPO] = [{"number": i, "head": {"sha": "z%d" % i}, "state": "open"} for i in range(12)] + self.gitea.pulls[REPO]
        self.scan()
        self.assertEqual(self.posted_ids(), [100])

    def test_page_cap_is_an_error(self):
        self.api = app.GiteaApi(self.gitea, page_limit=1, max_pages=2)  # 3 runners need 3 pages
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertNoPosts()
        self.assertEqual(self.metrics.get("errors_total", {"stage": "runners"}), 1)
        self.assertIn("more than 2 pages", s["errors"][0])

    def test_malformed_list_is_an_error(self):
        self.candidate_pr_run()
        self.gitea.fail[("GET", r"/runs/100/jobs$", None)] = 200  # 200 with an empty body: no jobs list
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertEqual(self.metrics.get("errors_total", {"stage": "jobs"}), 1)


# --- ledgers, caps, kill switch -------------------------------------------------------------------
class Ledgers(Base):
    def test_dedupe_across_scans_live(self):
        self.candidate_pr_run()
        self.scan()
        s = self.scan(now=NOW + 60)
        self.assertEqual(self.posted_ids(), [100])
        self.assertEqual(s["skipped"], {"tombstone": 1})
        self.assertEqual(len(self.store.ledger("live")), 1)

    def test_dedupe_across_scans_shadow(self):
        self.candidate_pr_run()
        self.scan(self.cfg(dry_run=True))
        s = self.scan(self.cfg(dry_run=True), now=NOW + 60)
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"tombstone": 1})
        self.assertEqual(len(self.store.ledger("shadow")), 1)

    def test_shadow_tombstone_blocks_a_later_live_rerun(self):
        self.candidate_pr_run()
        self.scan(self.cfg(dry_run=True))
        s = self.scan(self.cfg(dry_run=False), now=NOW + 60)
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"tombstone": 1})

    def test_tombstone_survives_after_lookback(self):
        self.candidate_pr_run()
        self.store.seed(runner_seen=seen_lost(), live=[entry(REPO, 100, NOW - 3 * 3600)])  # older than LOOKBACK
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"tombstone": 1})
        self.assertEqual([e["run_id"] for e in self.store.ledger("live")], [100])

    def test_tombstone_pruned_after_retention(self):
        self.store.seed(runner_seen=seen_lost(), live=[entry(REPO, 100, NOW - 91 * 86400)])
        self.scan()
        self.assertEqual(self.store.ledger("live"), [])

    def test_per_scan_cap(self):
        for i in range(4):
            self.candidate_pr_run(rid=100 + i, sha="s%d" % i, pr=7 + i)
        s = self.scan()
        self.assertEqual(self.posted_ids(), [103, 102, 101])  # newest first; the oldest is capped
        self.assertEqual(s["skipped"], {"cap_scan": 1})
        self.assertEqual(self.metrics.get("candidates", {"repo": REPO}), 4)
        # The capped run is not tombstoned: it is picked up by the next scan.
        self.scan(now=NOW + 60)
        self.assertEqual(sorted(self.posted_ids()), [100, 101, 102, 103])

    def test_reconcile_retries_share_the_per_scan_budget(self):
        # 3 uncertain entries whose runs are unchanged + 3 fresh candidates: at most 3 POSTs.
        live = []
        for i in range(3):
            rid, sha, pr = 300 + i, "u%d" % i, 30 + i
            self.gitea.runs[REPO].append(mk_run(rid, sha=sha))
            self.gitea.jobs[(REPO, rid)] = [mk_job(rid * 10, rid, CLOUD_LOST)]
            self.gitea.pulls[REPO].append({"number": pr, "head": {"sha": sha}, "state": "open"})
            live.append(entry(REPO, rid, NOW - 60, outcome="uncertain", attempts=1, sha=sha,
                              ref={"kind": "pr", "number": pr, "head_sha": sha}))
        self.store.seed(runner_seen=seen_lost(), live=live)
        for i in range(3):
            self.candidate_pr_run(rid=100 + i, sha="s%d" % i, pr=7 + i)
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertEqual(len(self.gitea.posts), 3)
        self.assertEqual(sorted(self.posted_ids()), [300, 301, 302])  # reconcile runs first
        self.assertEqual(s["skipped"], {"cap_scan": 3, "tombstone": 3})  # the uncertain runs are G3-skipped
        # Deferred fresh candidates are not tombstoned: the next scan takes them.
        self.scan(now=NOW + 60)
        self.assertEqual(len(self.gitea.posts), 6)

    def test_reconcile_retry_deferred_by_cap_stays_uncertain(self):
        self.gitea.runs[REPO].append(mk_run(300, sha="u0"))
        self.gitea.jobs[(REPO, 300)] = [mk_job(3000, 300, CLOUD_LOST)]
        self.gitea.pulls[REPO].append({"number": 30, "head": {"sha": "u0"}, "state": "open"})
        self.store.seed(runner_seen=seen_lost(),
                        live=[entry(REPO, 300, NOW - 60, outcome="uncertain", attempts=1, sha="u0",
                                    ref={"kind": "pr", "number": 30, "head_sha": "u0"})])
        self.scan(self.cfg(max_reruns_per_scan=0))
        self.assertNoPosts()
        self.assertEqual(self.store.ledger("live")[0]["outcome"], "uncertain")
        self.assertEqual(self.metrics.get("skipped_total", {"repo": REPO, "reason": "cap_scan"}), 1)

    def test_kill_switch_patched_during_the_reservation_stops_the_post(self):
        for i in range(2):
            self.candidate_pr_run(rid=100 + i, sha="s%d" % i, pr=7 + i)
        real_write = self.store.write
        flipped = {"done": False}

        def operator_races(data, rv):
            # The operator's `kubectl patch disabled=true` lands between our read and the
            # reservation write: our PUT conflicts, the retry re-reads and imports the switch.
            if not flipped["done"] and any(e.get("outcome") == "reserved" for e in json.loads(data.get("live", "[]"))):
                flipped["done"] = True
                self.store.data["disabled"] = "true"
                self.store.rv = str(int(self.store.rv) + 1)
                raise app.StateConflict("409: patched underneath")
            return real_write(data, rv)

        self.store.write = operator_races
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertNoPosts()
        live = self.store.ledger("live")
        self.assertEqual([(e["outcome"], e["reason"]) for e in live], [("rejected", "disabled")])
        self.assertEqual(s["skipped"], {"disabled": 1})  # the second candidate: nothing else submitted
        self.assertEqual(self.metrics.get("reruns_total", {"repo": REPO, "mode": "live"}), 0)
        self.assertEqual(self.store.data["disabled"], "true")

    def _disable_lands_on_write_where(self, predicate):
        """The operator's `kubectl patch disabled=true` lands between our read and the first
        write matching `predicate`: that PUT conflicts, the retry re-reads and imports it."""
        real_write = self.store.write
        flipped = {"done": False}

        def operator_races(data, rv):
            if not flipped["done"] and any(predicate(e) for e in json.loads(data.get("live", "[]"))):
                flipped["done"] = True
                self.store.data["disabled"] = "true"
                self.store.rv = str(int(self.store.rv) + 1)
                raise app.StateConflict("409: patched underneath")
            return real_write(data, rv)

        self.store.write = operator_races

    def test_kill_switch_imported_by_the_attempt_write_stops_an_initial_submission(self):
        for i in range(2):
            self.candidate_pr_run(rid=100 + i, sha="s%d" % i, pr=7 + i)
        self._disable_lands_on_write_where(lambda e: e.get("attempts") == 1 and e["outcome"] == "reserved")
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertNoPosts()
        live = self.store.ledger("live")
        self.assertEqual([(e["outcome"], e["reason"], e["attempts"], e["posts"]) for e in live],
                         [("rejected", "disabled", 0, [])])
        self.assertEqual(s["skipped"], {"disabled": 1})
        self.assertEqual(self.store.data["disabled"], "true")

    def test_kill_switch_imported_by_the_attempt_write_stops_a_reconcile_retry(self):
        self.gitea.runs[REPO].append(mk_run(300, sha="u0"))
        self.gitea.jobs[(REPO, 300)] = [mk_job(3000, 300, CLOUD_LOST)]
        self.gitea.pulls[REPO].append({"number": 30, "head": {"sha": "u0"}, "state": "open"})
        self.store.seed(runner_seen=seen_lost(),
                        live=[entry(REPO, 300, NOW - 60, outcome="uncertain", attempts=1, sha="u0",
                                    ref={"kind": "pr", "number": 30, "head_sha": "u0"})])
        self.candidate_pr_run()  # a fresh candidate behind the retry: must not be submitted either
        self._disable_lands_on_write_where(lambda e: e.get("attempts") == 2)
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertNoPosts()
        live = {e["run_id"]: e for e in self.store.ledger("live")}
        self.assertEqual((live[300]["outcome"], live[300]["reason"], live[300]["attempts"]), ("rejected", "disabled", 1))
        self.assertEqual(live[300]["posts"], [NOW - 60])
        self.assertEqual(s["skipped"], {"disabled": 1, "tombstone": 1})  # run 300 is G3-skipped in the list

    def test_day_cap_counts_submissions_including_retries_across_scans(self):
        # Cap 4. Three recent POSTs on disk (two confirmed, one uncertain). The uncertain entry's
        # retry takes the 4th slot; the fresh candidate is cap_day - and stays so next scan,
        # because the retry is a durable submission, not a reservation that vanishes.
        self.gitea.runs[REPO].append(mk_run(300, sha="u0"))
        self.gitea.jobs[(REPO, 300)] = [mk_job(3000, 300, CLOUD_LOST)]
        self.gitea.pulls[REPO].append({"number": 30, "head": {"sha": "u0"}, "state": "open"})
        live = [entry(REPO, 900, NOW - 3600), entry(REPO, 901, NOW - 3600),
                entry(REPO, 300, NOW - 60, outcome="uncertain", attempts=1, sha="u0",
                      ref={"kind": "pr", "number": 30, "head_sha": "u0"})]
        self.store.seed(runner_seen=seen_lost(), live=live)
        self.candidate_pr_run()
        cfg = self.cfg(max_reruns_per_day=4)
        s = self.scan(cfg)
        self.assertTrue(s["ok"], s["errors"])
        self.assertEqual(self.posted_ids(), [300])
        self.assertEqual(s["skipped"], {"cap_day": 1, "tombstone": 1})
        self.assertEqual(self.metrics.get("reruns_last_24h", {"mode": "live"}), 4)
        s = self.scan(cfg, now=NOW + 60)
        self.assertEqual(self.posted_ids(), [300])  # a second scan does not reset the budget
        self.assertEqual(s["skipped"], {"cap_day": 1, "tombstone": 1})
        posts = {e["run_id"]: e.get("posts") for e in self.store.ledger("live")}
        self.assertEqual(posts[300], [NOW - 60, NOW])

    def test_retry_of_an_uncertain_entry_is_itself_capped_by_the_day(self):
        self.gitea.runs[REPO].append(mk_run(300, sha="u0"))
        self.gitea.jobs[(REPO, 300)] = [mk_job(3000, 300, CLOUD_LOST)]
        self.gitea.pulls[REPO].append({"number": 30, "head": {"sha": "u0"}, "state": "open"})
        live = [entry(REPO, 900 + i, NOW - 3600) for i in range(19)]
        live.append(entry(REPO, 300, NOW - 60, outcome="uncertain", attempts=1, sha="u0",
                          ref={"kind": "pr", "number": 30, "head_sha": "u0"}))
        self.store.seed(runner_seen=seen_lost(), live=live)
        self.scan()  # 20 posts on disk already: the retry must wait
        self.assertNoPosts()
        self.assertEqual(self.store.ledger("live")[-1]["outcome"], "uncertain")

    def test_rejected_before_post_does_not_consume_the_day(self):
        # A reservation whose head moved before the POST submitted nothing: no `posts`, no slot.
        self.store.seed(runner_seen=seen_lost(),
                        live=[entry(REPO, 900 + i, NOW - 3600, outcome="rejected", attempts=0, posts=[]) for i in range(20)])
        self.candidate_pr_run()
        self.scan()
        self.assertEqual(self.posted_ids(), [100])

    def test_alert_read_series_exist_at_zero_from_the_first_scan(self):
        self.scan()
        out = self.metrics.render()
        for line in ("ci_rerun_watchdog_collateral_cancel_total 0",
                     'ci_rerun_watchdog_errors_total{stage="jobs"} 0',
                     'ci_rerun_watchdog_errors_total{stage="state_write"} 0',
                     'ci_rerun_watchdog_reruns_total{mode="live",repo="%s"} 0' % REPO,
                     'ci_rerun_watchdog_reruns_total{mode="dry_run",repo="%s"} 0' % REPO,
                     "ci_rerun_watchdog_unresolved 0"):
            self.assertIn(line + "\n", out)
        # touch() never overwrites a live value.
        self.metrics.inc("collateral_cancel_total")
        app.init_metrics(self.metrics, self.cfg())
        self.assertEqual(self.metrics.get("collateral_cancel_total"), 1)

    def test_settled_entries_older_than_the_lookback_compact_to_tombstones(self):
        old = entry(REPO, 900, NOW - 3 * 3600, outcome="confirmed", posted_at=NOW - 3 * 3600, post_checked=True)
        pending = entry(REPO, 901, NOW - 3 * 3600, outcome="uncertain")
        self.store.seed(runner_seen=seen_lost(), live=[old, pending])
        self.gitea.runs[REPO].append(mk_run(901, sha="old"))  # unchanged: stays uncertain -> unresolved path
        self.scan()
        live = {e["run_id"]: e for e in self.store.ledger("live")}
        self.assertEqual(live[900], {"repo": REPO, "run_id": 900, "reserved_at": NOW - 3 * 3600,
                                     "outcome": "confirmed", "posts": [NOW - 3 * 3600], "compact": True})
        self.assertNotIn("compact", live[901])  # pending entries are never compacted

    def test_full_entry_cap_compacts_the_oldest_and_tombstones_still_block(self):
        live = [entry(REPO, 1000 + i, NOW - 60 - i, outcome="confirmed", posted_at=NOW - 60 - i, post_checked=True)
                for i in range(2000)]
        live.append(entry(REPO, 100, NOW - 30, outcome="confirmed", post_checked=True))  # the candidate's tombstone
        self.store.seed(runner_seen=seen_lost(), live=live)
        self.candidate_pr_run()
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"tombstone": 1})
        ledger = self.store.ledger("live")
        full = [e for e in ledger if not e.get("compact")]
        self.assertEqual(len(ledger), 2001)
        self.assertLessEqual(len(full), 500)
        # The newest full entries survive; the oldest were compacted.
        self.assertIn(100, [e["run_id"] for e in full])
        self.assertNotIn(2999, [e["run_id"] for e in full])
        self.assertLess(len(self.store.data["live"]), 400_000)  # well under the 1 MiB ConfigMap ceiling

    def test_per_day_cap(self):
        self.store.seed(runner_seen=seen_lost(), live=[entry(REPO, 900 + i, NOW - 3600) for i in range(20)])
        self.candidate_pr_run()
        s = self.scan()
        self.assertNoPosts()
        self.assertEqual(s["skipped"], {"cap_day": 1})
        self.assertEqual(self.metrics.get("reruns_last_24h", {"mode": "live"}), 20)

    def test_per_day_cap_rolls_off(self):
        self.store.seed(runner_seen=seen_lost(), live=[entry(REPO, 900 + i, NOW - 86401) for i in range(20)])
        self.candidate_pr_run()
        self.scan()
        self.assertEqual(self.posted_ids(), [100])

    def test_ledgers_count_caps_separately(self):
        self.store.seed(runner_seen=seen_lost(), shadow=[entry(REPO, 900 + i, NOW - 3600, outcome="would_rerun") for i in range(20)])
        self.candidate_pr_run()
        self.scan(self.cfg(dry_run=False))
        self.assertEqual(self.posted_ids(), [100])
        self.assertEqual(self.metrics.get("reruns_last_24h", {"mode": "dry_run"}), 20)
        self.assertEqual(self.metrics.get("reruns_last_24h", {"mode": "live"}), 1)

    def test_disabled(self):
        self.store.seed(runner_seen={}, disabled="true")
        self.gitea.runners[0]["status"] = "idle"
        self.candidate_pr_run()
        s = self.scan()
        self.assertTrue(s["ok"])
        self.assertTrue(s["disabled"])
        self.assertNoPosts()
        self.assertEqual(self.metrics.get("disabled"), 1)
        self.assertEqual(self.metrics.get("last_scan_timestamp_seconds"), NOW)
        # Observation continues while disabled, so a loss during the pause is still stamped.
        self.assertEqual(json.loads(self.store.data["runner_seen"])[str(CLOUD_LOST)]["status"], "idle")
        self.assertEqual(self.store.data["disabled"], "true")

    def test_dry_run_issues_no_post_but_reserves_in_shadow(self):
        self.candidate_pr_run()
        s = self.scan(self.cfg(dry_run=True))
        self.assertTrue(s["ok"])
        self.assertNoPosts()
        self.assertEqual(self.store.ledger("live"), [])
        shadow = self.store.ledger("shadow")
        self.assertEqual([(e["run_id"], e["outcome"], e["sha"]) for e in shadow], [(100, "would_rerun", "s1")])
        self.assertEqual(self.metrics.get("reruns_total", {"repo": REPO, "mode": "dry_run"}), 1)
        self.assertEqual(self.metrics.get("reruns_total", {"repo": REPO, "mode": "live"}), 0)
        self.assertEqual(self.metrics.get("dry_run"), 1)
        self.assertEqual(s["reruns"], [{"repo": REPO, "run_id": 100, "mode": "dry_run"}])

    def test_reserve_before_post_ordering(self):
        self.candidate_pr_run()
        self.scan()
        reserving = [seq for seq, data in self.store.writes
                     if any(e["run_id"] == 100 and e["outcome"] == "reserved" for e in json.loads(data["live"]))]
        self.assertTrue(reserving, "no write carried the reservation")
        self.assertLess(min(reserving), self.gitea.posts[0][0])

    def test_attempt_is_persisted_before_the_post(self):
        self.candidate_pr_run()
        self.scan()
        attempt_writes = [seq for seq, data in self.store.writes
                          if any(e["run_id"] == 100 and e.get("attempts") == 1 and e["outcome"] == "reserved"
                                 for e in json.loads(data["live"]))]
        self.assertTrue(attempt_writes, "no write carried attempts=1 before the outcome")
        self.assertLess(min(attempt_writes), self.gitea.posts[0][0])

    def test_failed_attempt_write_means_no_post(self):
        self.candidate_pr_run()
        real_write = self.store.write

        def fail_attempt_write(data, rv):
            if any(e.get("attempts") == 1 for e in json.loads(data.get("live", "[]"))):
                raise app.StateError("disk on fire")
            return real_write(data, rv)

        self.store.write = fail_attempt_write
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertNoPosts()
        self.assertEqual(self.store.ledger("live")[0]["attempts"], 0)  # the disk never saw an attempt

    def test_outcome_write_failure_after_the_post_cannot_exceed_max_attempts(self):
        # The POST went out, the write of its outcome failed: the disk already carries
        # attempts=1, so reconcile retries at most ONCE more and never a third time.
        self.candidate_pr_run()
        self.gitea.post_responses[(REPO, 100)] = "timeout"
        real_write = self.store.write

        def fail_outcome_write(data, rv):
            if any(e.get("outcome") == "uncertain" for e in json.loads(data.get("live", "[]"))):
                raise app.StateError("disk on fire")
            return real_write(data, rv)

        self.store.write = fail_outcome_write
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertEqual(self.posted_ids(), [100])
        e = self.store.ledger("live")[0]
        self.assertEqual((e["outcome"], e["attempts"]), ("reserved", 1))
        self.store.write = real_write
        self.scan(now=NOW + 60)   # reconcile: unchanged, attempts 1 < 2 -> one retry
        self.scan(now=NOW + 120)  # reconcile: unchanged, attempts 2 -> unresolved
        self.scan(now=NOW + 180)
        self.assertEqual(self.posted_ids(), [100, 100])
        self.assertEqual(self.store.ledger("live")[0]["outcome"], "unresolved")

    def test_failed_reservation_write_means_no_post(self):
        self.candidate_pr_run()
        self.store.errors_to_inject = 1  # the FIRST write is the runner observation
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertNoPosts()
        self.assertEqual(self.metrics.get("errors_total", {"stage": "state_write"}), 1)

    def test_reservation_write_failure_after_observation_means_no_post(self):
        self.candidate_pr_run()
        real_write = self.store.write
        calls = {"n": 0}

        def flaky(data, rv):
            calls["n"] += 1
            if any(e.get("outcome") == "reserved" for e in json.loads(data.get("live", "[]"))):
                raise app.StateError("disk on fire")
            return real_write(data, rv)

        self.store.write = flaky
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertNoPosts()

    def test_state_conflict_retried_once_keeping_operator_keys(self):
        self.candidate_pr_run()
        self.store.conflicts_to_inject = 1
        # Simulate the operator's `kubectl patch` landing between our read and write.
        self.store.data["ack_unresolved_before"] = "123"
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertEqual(self.store.data["ack_unresolved_before"], "123")

    def test_two_conflicts_abort(self):
        self.candidate_pr_run()
        self.store.conflicts_to_inject = 2
        s = self.scan()
        self.assertFalse(s["ok"])
        self.assertNoPosts()
        self.assertEqual(self.metrics.get("errors_total", {"stage": "state_write"}), 1)

    def test_state_created_when_missing(self):
        self.store.data = None
        self.store.rv = None
        self.gitea.runners[0]["status"] = "idle"
        s = self.scan()
        self.assertTrue(s["ok"], s["errors"])
        self.assertIn("runner_seen", self.store.data)

    def test_unlisted_repo_metric_and_candidate_gauge_reset(self):
        self.candidate_pr_run()
        self.scan()
        self.assertEqual(self.metrics.get("candidates", {"repo": REPO}), 1)
        self.scan(now=NOW + 60)
        self.assertEqual(self.metrics.get("candidates", {"repo": REPO}), 0)  # tombstoned now


# --- POST outcomes, reconciliation, collateral ------------------------------------------------------
class Outcomes(Base):
    def test_400_rejected(self):
        self.candidate_pr_run()
        self.gitea.post_responses[(REPO, 100)] = 400
        self.scan()
        e = self.store.ledger("live")[0]
        self.assertEqual((e["outcome"], e["attempts"]), ("rejected", 1))
        self.scan(now=NOW + 60)
        self.assertEqual(self.posted_ids(), [100])  # rejected still tombstones

    def test_head_moved_between_check_and_post_is_rejected_without_post(self):
        self.candidate_pr_run()
        real = self.gitea.__call__

        def moving(method, path, params=None, body=None, timeout=None):
            # The reservation write is the trigger: right after it, the PR moves on.
            if method == "GET" and path.endswith("/pulls") and any("reserved" in d.get("live", "") for _s, d in self.store.writes):
                self.gitea.pulls[REPO][0]["head"]["sha"] = "s2"
            return real(method, path, params, body, timeout)

        self.api = app.GiteaApi(moving, page_limit=10)
        self.scan()
        self.assertNoPosts()
        e = self.store.ledger("live")[0]
        self.assertEqual((e["outcome"], e["reason"]), ("rejected", "pr_not_open"))

    def test_timeout_uncertain_then_run_left_failure_confirms(self):
        self.candidate_pr_run()
        self.gitea.post_responses[(REPO, 100)] = "timeout"
        self.scan()
        e = self.store.ledger("live")[0]
        self.assertEqual((e["outcome"], e["attempts"]), ("uncertain", 1))
        self.assertEqual(self.metrics.get("errors_total", {"stage": "rerun_post"}), 0)
        # Next scan the run is in_progress: the POST did land.
        self.gitea.runs[REPO][0].update(status="in_progress", conclusion="")
        self.scan(now=NOW + 60)
        e = self.store.ledger("live")[0]
        self.assertEqual((e["outcome"], e["attempts"]), ("confirmed", 1))
        self.assertEqual(len(self.gitea.posts), 1)

    def test_timeout_uncertain_then_unchanged_retries_once(self):
        self.candidate_pr_run()
        self.gitea.post_responses[(REPO, 100)] = "timeout"
        self.scan()
        self.gitea.post_responses[(REPO, 100)] = 201
        self.scan(now=NOW + 60)
        e = self.store.ledger("live")[0]
        self.assertEqual((e["outcome"], e["attempts"]), ("confirmed", 2))
        self.assertEqual(self.posted_ids(), [100, 100])

    def test_uncertain_twice_then_unresolved_and_acknowledged(self):
        self.candidate_pr_run()
        self.gitea.post_responses[(REPO, 100)] = "timeout"
        self.scan()
        self.scan(now=NOW + 60)
        e = self.store.ledger("live")[0]
        self.assertEqual((e["outcome"], e["attempts"]), ("uncertain", 2))
        self.scan(now=NOW + 120)
        e = self.store.ledger("live")[0]
        self.assertEqual(e["outcome"], "unresolved")
        self.assertEqual(self.metrics.get("unresolved"), 1)
        self.assertEqual(self.posted_ids(), [100, 100])  # never a third POST
        self.store.data["ack_unresolved_before"] = str(NOW + 120)
        self.scan(now=NOW + 180)
        self.assertEqual(self.metrics.get("unresolved"), 0)
        self.assertEqual(self.store.ledger("live")[0]["outcome"], "unresolved_acked")

    def test_unexpected_status_is_uncertain(self):
        self.candidate_pr_run()
        self.gitea.post_responses[(REPO, 100)] = 503
        self.scan()
        self.assertEqual(self.store.ledger("live")[0]["outcome"], "uncertain")

    def test_reserved_entry_from_a_crash_is_reconciled(self):
        # Crashed after the reservation write, before the POST: no POST happened, run unchanged.
        self.candidate_pr_run()
        self.store.seed(runner_seen=seen_lost(), live=[entry(REPO, 100, NOW - 60, outcome="reserved", attempts=0, sha="s1",
                                                              ref={"kind": "pr", "number": 7, "head_sha": "s1"})])
        self.scan()
        e = self.store.ledger("live")[0]
        self.assertEqual((e["outcome"], e["attempts"]), ("confirmed", 1))
        self.assertEqual(self.posted_ids(), [100])

    def test_reconcile_retry_respects_head_gates(self):
        self.candidate_pr_run()
        self.gitea.post_responses[(REPO, 100)] = "timeout"
        self.scan()
        self.gitea.pulls[REPO] = []  # PR closed before the retry
        self.scan(now=NOW + 60)
        e = self.store.ledger("live")[0]
        self.assertEqual((e["outcome"], e["reason"]), ("rejected", "pr_not_open"))
        self.assertEqual(len(self.gitea.posts), 1)

    def test_collateral_cancel_detected_and_compensated(self):
        self.candidate_pr_run()
        self.scan()  # POST at NOW
        # A push landed seconds after: PR head is s2, and s2's run of the same workflow was
        # cancelled 30 s after our POST (cancel-in-progress by the jobs we queued).
        self.gitea.pulls[REPO][0]["head"]["sha"] = "s2"
        self.gitea.runs[REPO].append(mk_run(102, sha="s2", conclusion="cancelled", completed=NOW + 30))
        s = self.scan(now=NOW + 60)
        self.assertTrue(s["ok"], s["errors"])
        self.assertEqual(self.metrics.get("collateral_cancel_total"), 1)
        self.assertEqual(s["collateral"], [{"repo": REPO, "run_id": 102, "caused_by": 100}])
        self.assertEqual(self.posted_ids(), [100, 102])
        live = {e["run_id"]: e for e in self.store.ledger("live")}
        self.assertEqual(live[102]["collateral_of"], 100)
        self.assertEqual(live[102]["outcome"], "confirmed")
        self.assertTrue(live[100]["post_checked"])
        # Once only.
        self.scan(now=NOW + 120)
        self.assertEqual(self.metrics.get("collateral_cancel_total"), 1)
        self.assertEqual(self.posted_ids(), [100, 102])

    def test_cancel_outside_the_window_is_not_collateral(self):
        self.candidate_pr_run()
        self.scan()
        self.gitea.pulls[REPO][0]["head"]["sha"] = "s2"
        self.gitea.runs[REPO].append(mk_run(102, sha="s2", conclusion="cancelled", completed=NOW + 300))
        self.scan(now=NOW + 360)
        self.assertEqual(self.metrics.get("collateral_cancel_total"), 0)
        self.assertEqual(self.posted_ids(), [100])

    def test_post_check_window_closes(self):
        self.candidate_pr_run()
        self.scan()
        self.scan(now=NOW + 601)
        self.assertTrue(self.store.ledger("live")[0]["post_checked"])
        pulls_calls = [c for c in self.gitea.calls if c[1].endswith("/pulls")]
        n = len(pulls_calls)
        self.scan(now=NOW + 700)
        self.assertEqual(len([c for c in self.gitea.calls if c[1].endswith("/pulls")]), n)  # no more lookups

    def test_no_post_check_in_dry_run(self):
        self.candidate_pr_run()
        self.scan(self.cfg(dry_run=True))
        self.gitea.pulls[REPO][0]["head"]["sha"] = "s2"
        self.gitea.runs[REPO].append(mk_run(102, sha="s2", conclusion="cancelled", completed=NOW + 30))
        self.scan(self.cfg(dry_run=True), now=NOW + 60)
        self.assertEqual(self.metrics.get("collateral_cancel_total"), 0)
        self.assertNoPosts()


# --- the real state store against a fake API server ------------------------------------------------
class KubeStateStore(unittest.TestCase):
    """KubeState against a scripted urlopen: 404 -> create, PUT carries resourceVersion, 409 ->
    StateConflict, other statuses -> StateError, and a lost connection -> StateError."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for name, body in (("token", "sa-token"), ("ca.crt", "not-a-cert"), ("namespace", "ns1")):
            with open(pathlib.Path(self.tmp.name) / name, "w") as f:
                f.write(body)
        self.store = app.KubeState("ns1", "cm1", host="https://api", sa_dir=self.tmp.name)
        self.store._context = lambda: None  # ca.crt above is not a real PEM
        self.requests = []
        self.script = []
        self.orig = app.urllib.request.urlopen
        app.urllib.request.urlopen = self._urlopen

    def tearDown(self):
        app.urllib.request.urlopen = self.orig
        self.tmp.cleanup()

    def _urlopen(self, req, timeout=None, context=None):
        self.requests.append((req.get_method(), req.full_url, req.data, req.get_header("Authorization")))
        status, body = self.script.pop(0)
        if isinstance(status, Exception):
            raise status
        if status >= 400:
            raise app.urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(b""))

        class Resp:
            def __init__(s):
                s.status = status

            def read(s):
                return json.dumps(body).encode()

            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

        return Resp()

    def test_read_missing_then_create(self):
        self.script = [(404, None), (201, {"metadata": {"resourceVersion": "5"}})]
        self.assertEqual(self.store.read(), (None, None))
        rv = self.store.write({"live": "[]"}, None)
        self.assertEqual(rv, "5")
        method, url, data, auth = self.requests[1]
        self.assertEqual((method, url), ("POST", "https://api/api/v1/namespaces/ns1/configmaps"))
        self.assertEqual(auth, "Bearer sa-token")
        body = json.loads(data)
        self.assertEqual(body["data"], {"live": "[]"})
        self.assertNotIn("resourceVersion", body["metadata"])

    def test_read_then_put_with_resource_version(self):
        self.script = [(200, {"metadata": {"resourceVersion": "7"}, "data": {"disabled": "true"}}),
                       (200, {"metadata": {"resourceVersion": "8"}})]
        data, rv = self.store.read()
        self.assertEqual((data, rv), ({"disabled": "true"}, "7"))
        self.assertEqual(self.store.write(data, rv), "8")
        method, url, body, _auth = self.requests[1]
        self.assertEqual((method, url), ("PUT", "https://api/api/v1/namespaces/ns1/configmaps/cm1"))
        self.assertEqual(json.loads(body)["metadata"]["resourceVersion"], "7")

    def test_conflict_and_errors(self):
        self.script = [(409, None)]
        with self.assertRaises(app.StateConflict):
            self.store.write({}, "1")
        self.script = [(403, None)]
        with self.assertRaises(app.StateError):
            self.store.write({}, "1")
        self.script = [(500, None)]
        with self.assertRaises(app.StateError):
            self.store.read()
        self.script = [(app.urllib.error.URLError("down"), None)]
        with self.assertRaises(app.StateError):
            self.store.read()

    def test_state_wrapper_maps_store_errors_to_stages(self):
        self.script = [(500, None)]
        st = app.State(self.store)
        with self.assertRaises(app.ApiError) as cm:
            st.load()
        self.assertEqual(cm.exception.stage, "state_read")
        self.script = [(403, None)]
        with self.assertRaises(app.ApiError) as cm:
            st.save()
        self.assertEqual(cm.exception.stage, "state_write")


# --- plumbing -------------------------------------------------------------------------------------
class Plumbing(unittest.TestCase):
    def test_parse_ts(self):
        self.assertIsNone(app.parse_ts("0001-01-01T00:00:00Z"))
        self.assertIsNone(app.parse_ts("1970-01-01T00:00:00Z"))
        self.assertIsNone(app.parse_ts(""))
        self.assertIsNone(app.parse_ts(None))
        self.assertIsNone(app.parse_ts("garbage"))
        self.assertEqual(app.parse_ts("2026-09-23T10:00:00Z"), app.parse_ts("2026-09-23T13:00:00+03:00"))

    def test_metrics_render_escapes_and_types(self):
        m = app.Metrics()
        m.inc("skipped_total", {"repo": 'a"b\\c', "reason": "x\ny"})
        m.set("last_scan_timestamp_seconds", 1.5)
        out = m.render()
        self.assertIn('ci_rerun_watchdog_skipped_total{reason="x\\ny",repo="a\\"b\\\\c"} 1', out)
        self.assertIn("# TYPE ci_rerun_watchdog_skipped_total counter", out)
        self.assertIn("ci_rerun_watchdog_last_scan_timestamp_seconds 1.5", out)
        self.assertTrue(out.endswith("\n"))

    def test_config_from_env(self):
        cfg = app.Config.from_env({"DRY_RUN": "false", "REPOS": "a/b, c/d", "MAX_RERUNS_PER_DAY": "7",
                                   "STATE_NAMESPACE": "ns", "GITEA_URL": "http://g:3000/"})
        self.assertFalse(cfg.dry_run)
        self.assertEqual(cfg.repos, ["a/b", "c/d"])
        self.assertEqual(cfg.max_reruns_per_day, 7)
        self.assertEqual(cfg.gitea_url, "http://g:3000")
        self.assertEqual(cfg.loss_reap_window_seconds, 1200)
        self.assertEqual(app.Config.from_env({"STATE_NAMESPACE": "ns", "LOSS_REAP_WINDOW_SECONDS": "900"}).loss_reap_window_seconds, 900)
        self.assertTrue(app.Config.from_env({"STATE_NAMESPACE": "ns"}).dry_run)  # the default is shadow
        with self.assertRaises(TypeError):
            app.Config(nope=1)

    def test_transport_sends_git_user_agent(self):
        t = app.UrllibTransport("http://gitea:3000", "tok")
        captured = {}

        class Resp:
            status = 200
            headers = {}

            def read(self):
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None, context=None):
            captured["req"] = req
            return Resp()

        orig = app.urllib.request.urlopen
        app.urllib.request.urlopen = fake_urlopen
        try:
            t("GET", "/orgs/x/repos", {"page": 1})
        finally:
            app.urllib.request.urlopen = orig
        req = captured["req"]
        self.assertEqual(req.get_header("User-agent"), "git/2.47.0")
        self.assertEqual(req.get_header("Authorization"), "token tok")
        self.assertEqual(req.full_url, "http://gitea:3000/api/v1/orgs/x/repos?page=1")

    def test_transport_error_on_no_answer(self):
        t = app.UrllibTransport("http://gitea:3000", "tok")

        def refuse(req, timeout=None, context=None):
            raise app.urllib.error.URLError("connection refused")

        orig = app.urllib.request.urlopen
        app.urllib.request.urlopen = refuse
        try:
            with self.assertRaises(app.TransportError):
                t("GET", "/orgs/x/repos")
        finally:
            app.urllib.request.urlopen = orig

    def test_http_endpoints(self):
        srv = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = "http://127.0.0.1:%d" % srv.server_address[1]
            with app.urllib.request.urlopen(base + "/healthz", timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertTrue(json.loads(r.read())["ok"])
            with app.urllib.request.urlopen(base + "/metrics", timeout=5) as r:
                body = r.read().decode()
                self.assertIn("# TYPE ci_rerun_watchdog_reruns_total counter", body)
            with self.assertRaises(app.urllib.error.HTTPError) as cm:
                app.urllib.request.urlopen(base + "/nope", timeout=5)
            self.assertEqual(cm.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_ref_family(self):
        self.assertEqual(app.ref_family("pull_request"), "pr")
        self.assertEqual(app.ref_family("pull_request_target"), "pr")
        for ev in ("push", "schedule", "workflow_dispatch", "", None):
            self.assertEqual(app.ref_family(ev), "branch")


# --- runner status gauges (monitoring only; ci-runners-gitea-rules.yaml reads them) --------------
def label_objs(*names):
    """Runner labels as Gitea returns them."""
    return [{"id": i + 1, "name": n, "type": "custom"} for i, n in enumerate(names)]


class RunnerStatus(Base):
    def setUp(self):
        super().setUp()
        self.gitea.runners = [
            {"id": AILAB, "name": "ci-runner-1", "status": "idle", "busy": False, "disabled": False,
             "labels": label_objs("self-hosted-hv", "workbricks-pr")},
            {"id": CLOUD_LOST, "name": "cloud-ci-1", "status": "offline", "busy": False, "disabled": False,
             "labels": label_objs("self-hosted-hv")},
            {"id": CLOUD_UP, "name": "cloud-ci-2", "status": "active", "busy": True, "disabled": True,
             "labels": label_objs("self-hosted-hv", "workbricks-pr")},
        ]
        self.gitea.org_jobs = {
            "queued": [{"id": 500, "labels": ["self-hosted-hv"], "created_at": ts(NOW - 600)},
                       {"id": 501, "labels": ["self-hosted-hv", "workbricks-pr"], "created_at": ts(NOW - 120)},
                       {"id": 502, "labels": ["ubuntu-latest"], "created_at": ts(NOW - 60)}],
            "in_progress": [{"id": 600, "runner_id": CLOUD_UP, "started_at": ts(NOW - 300)},
                            {"id": 601, "runner_id": CLOUD_UP, "started_at": ts(NOW - 7200)},
                            {"id": 602, "runner_id": 0, "started_at": ts(NOW - 10)}],  # not picked yet
        }

    @staticmethod
    def r(name, rid):
        return {"runner": name, "runner_id": str(rid)}

    def test_one_scan_publishes_every_runner_and_the_queue(self):
        self.assertTrue(self.scan()["ok"])
        g = self.metrics.get
        r1, c1, c2 = self.r("ci-runner-1", AILAB), self.r("cloud-ci-1", CLOUD_LOST), self.r("cloud-ci-2", CLOUD_UP)
        self.assertEqual([g("runner_online", x) for x in (r1, c1, c2)], [1, 0, 1])  # any status but offline
        self.assertEqual([g("runner_disabled", x) for x in (r1, c1, c2)], [0, 0, 1])
        self.assertEqual([g("runner_running_jobs", x) for x in (r1, c1, c2)], [0, 0, 2])  # runner 0 is no runner
        self.assertEqual(g("runner_oldest_running_job_seconds", c2), 7200)
        self.assertEqual(g("runner_oldest_running_job_seconds", r1), 0)
        # A job is eligible when the runner carries every runs-on label (Gitea's matching).
        self.assertEqual([g("runner_eligible_queued_jobs", x) for x in (r1, c1, c2)], [2, 1, 2])
        self.assertEqual(g("queued_jobs"), 3)
        # Only ci-runner-1 is online and not paused; nobody carries ubuntu-latest.
        self.assertEqual(g("unschedulable_queued_jobs"), 1)
        self.assertEqual(g("oldest_queued_job_seconds"), 600)
        self.assertEqual(g("runners_observed_timestamp_seconds"), NOW)
        out = self.metrics.render()
        self.assertIn('ci_rerun_watchdog_runner_online{runner="cloud-ci-2",runner_id="%d"} 1\n' % CLOUD_UP, out)
        self.assertIn("ci_rerun_watchdog_runner_oldest_running_job_seconds"
                      '{runner="cloud-ci-2",runner_id="%d"} 7200\n' % CLOUD_UP, out)

    def test_an_empty_queue_reads_zero_not_absent(self):
        self.gitea.org_jobs = {"queued": [], "in_progress": []}
        self.scan()
        out = self.metrics.render()
        for line in ("ci_rerun_watchdog_queued_jobs 0", "ci_rerun_watchdog_unschedulable_queued_jobs 0",
                     "ci_rerun_watchdog_oldest_queued_job_seconds 0"):
            self.assertIn(line + "\n", out)

    def test_a_runner_gone_from_gitea_leaves_the_gauges(self):
        self.scan()
        self.gitea.runners = [x for x in self.gitea.runners if x["name"] != "cloud-ci-1"]
        self.scan(now=NOW + 60)
        out = self.metrics.render()
        self.assertNotIn('runner="cloud-ci-1"', out)
        self.assertIn('runner="ci-runner-1"', out)
        self.assertEqual(self.metrics.get("runners_observed_timestamp_seconds"), NOW + 60)

    def test_malformed_jobs_are_skipped_not_fatal(self):
        self.gitea.org_jobs["queued"] = [None, {"id": 1, "labels": None, "created_at": None}]
        self.gitea.org_jobs["in_progress"] = ["junk", {"id": 2, "runner_id": "x"}]
        self.assertTrue(self.scan()["ok"])
        self.assertEqual(self.metrics.get("queued_jobs"), 1)  # the malformed dict counts, `None` does not
        self.assertEqual(self.metrics.get("runner_running_jobs", self.r("cloud-ci-2", CLOUD_UP)), 0)

    def test_replace_swaps_a_metric_whole(self):
        m = app.Metrics()
        m.set("runner_online", 1, self.r("old", 1))
        m.set("queued_jobs", 4)
        m.replace({"runner_online": [(self.r("new", 2), 0)]})
        out = m.render()
        self.assertNotIn('runner="old"', out)
        self.assertIn('ci_rerun_watchdog_runner_online{runner="new",runner_id="2"} 0\n', out)
        self.assertIn("ci_rerun_watchdog_queued_jobs 4\n", out)  # a metric not named is left alone


class RunnerStatusFailure(Base):
    """The default runners, so the rerun path sees exactly what its own tests give it."""

    def test_the_error_counters_exist_from_the_first_scrape(self):
        app.init_metrics(self.metrics, self.cfg())
        out = self.metrics.render()
        for stage in app.OBSERVE_STAGES:
            self.assertIn('ci_rerun_watchdog_runner_observe_errors_total{stage="%s"} 0\n' % stage, out)

    def test_a_failed_job_read_neither_aborts_the_scan_nor_moves_the_timestamp(self):
        self.candidate_pr_run()
        self.gitea.fail[("GET", r"^/orgs/[^/]+/actions/jobs$", None)] = 502
        summary = self.scan()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.posted_ids(), [100])  # the rerun path is untouched
        self.assertEqual(self.metrics.get("runner_observe_errors_total", {"stage": "org_jobs"}), 1)
        self.assertEqual(sum(self.metrics.get("errors_total", {"stage": s}) for s in app.KNOWN_STAGES), 0)
        self.assertNotIn("\nci_rerun_watchdog_runners_observed_timestamp_seconds ", self.metrics.render())

    def test_the_observation_comes_after_the_rerun_path(self):
        """Its two paged GETs must never delay a rerun decision (review of #2800)."""
        self.candidate_pr_run()
        self.scan()
        calls = [(m, p) for m, p, _ in self.gitea.calls]
        post = next(i for i, (m, _) in enumerate(calls) if m == "POST")
        jobs = [i for i, (m, p) in enumerate(calls) if re.fullmatch(r"/orgs/[^/]+/actions/jobs", p)]
        self.assertEqual(len(jobs), 2)  # queued, then in_progress
        self.assertLess(post, min(jobs))

    def test_an_aborted_rerun_stage_still_observes(self):
        self.gitea.fail[("GET", r"^/orgs/[^/]+/repos$", None)] = 502
        summary = self.scan()
        self.assertFalse(summary["ok"])
        self.assertEqual(self.metrics.get("errors_total", {"stage": "org_repos"}), 1)
        self.assertEqual(self.metrics.get("runners_observed_timestamp_seconds"), NOW)

    def test_a_failed_runner_list_observes_nothing(self):
        self.gitea.fail[("GET", r"/actions/runners$", None)] = 502
        self.assertFalse(self.scan()["ok"])
        self.assertFalse(any(re.fullmatch(r"/orgs/[^/]+/actions/jobs", p) for _, p, _ in self.gitea.calls))
        self.assertNotIn("\nci_rerun_watchdog_runners_observed_timestamp_seconds ", self.metrics.render())

    def test_a_failure_after_a_success_keeps_the_last_values(self):
        self.scan()
        self.gitea.fail[("GET", r"^/orgs/[^/]+/actions/jobs$", None)] = 502
        self.assertTrue(self.scan(now=NOW + 60)["ok"])
        self.assertEqual(self.metrics.get("runners_observed_timestamp_seconds"), NOW)  # what alerts
        self.assertEqual(self.metrics.get("runner_online", {"runner": "ci-runner-1", "runner_id": str(AILAB)}), 1)


# --- the pause start (ci-runners-gitea-rules.yaml: CIRunnerPausedPastDeadline counts from it) -----
class PauseStart(Base):
    SINCE = "runner_disabled_since_timestamp_seconds"

    def setUp(self):
        super().setUp()
        self.gitea.runners = [
            {"id": AILAB, "name": "ci-runner-1", "status": "idle", "disabled": True, "labels": label_objs("self-hosted-hv")},
            {"id": CLOUD_UP, "name": "cloud-ci-2", "status": "idle", "disabled": False, "labels": label_objs("self-hosted-hv")},
        ]
        self.r1 = {"runner": "ci-runner-1", "runner_id": str(AILAB)}
        self.c2 = {"runner": "cloud-ci-2", "runner_id": str(CLOUD_UP)}

    def since_in_state(self, rid):
        return json.loads(self.store.data["runner_seen"]).get(str(rid), {}).get("disabled_since")

    def test_only_a_paused_runner_has_a_pause_start(self):
        self.assertTrue(self.scan()["ok"])
        out = self.metrics.render()
        self.assertIn('ci_rerun_watchdog_%s{runner="ci-runner-1",runner_id="%d"} %d\n' % (self.SINCE, AILAB, NOW), out)
        self.assertNotIn('%s{runner="cloud-ci-2"' % self.SINCE, out)
        self.assertEqual(self.since_in_state(AILAB), NOW)
        self.assertIsNone(self.since_in_state(CLOUD_UP))

    def test_the_first_sight_stays_across_scans_and_a_pod_restart(self):
        self.scan()
        self.scan(now=NOW + 60)
        self.metrics = app.Metrics()  # a new pod: the metrics are gone, the state ConfigMap is not
        self.scan(now=NOW + 3600)
        self.assertEqual(self.metrics.get(self.SINCE, self.r1), NOW)
        self.assertEqual(self.since_in_state(AILAB), NOW)

    def test_a_resume_ends_it_and_the_next_pause_starts_afresh(self):
        self.scan()
        self.gitea.runners[0]["disabled"] = False
        self.scan(now=NOW + 60)
        self.assertNotIn('%s{runner="ci-runner-1"' % self.SINCE, self.metrics.render())
        self.assertIsNone(self.since_in_state(AILAB))
        self.gitea.runners[0]["disabled"] = True
        self.scan(now=NOW + 120)
        self.assertEqual(self.metrics.get(self.SINCE, self.r1), NOW + 120)

    def test_a_runner_reported_without_the_disabled_field_is_not_paused(self):
        self.scan()
        del self.gitea.runners[0]["disabled"]
        self.scan(now=NOW + 60)
        self.assertIsNone(self.since_in_state(AILAB))
        self.assertEqual(self.metrics.get("runner_disabled", self.r1), 0)

    def test_a_failed_job_read_keeps_the_last_pause_start_and_the_state_keeps_the_new_one(self):
        self.gitea.fail[("GET", r"^/orgs/[^/]+/actions/jobs$", None)] = 502
        self.assertTrue(self.scan()["ok"])
        self.assertNotIn(self.SINCE + "{", self.metrics.render())  # nothing observed yet
        self.assertEqual(self.since_in_state(AILAB), NOW)  # but the first sight is kept
        del self.gitea.fail[("GET", r"^/orgs/[^/]+/actions/jobs$", None)]
        self.scan(now=NOW + 60)
        self.assertEqual(self.metrics.get(self.SINCE, self.r1), NOW)

    def test_the_rerun_gates_are_untouched_by_a_pause(self):
        """The default runners and a lost-runner candidate: a pause on another runner changes nothing."""
        self.gitea.runners = [mk_runner(CLOUD_LOST, "cloud-ci-1", "offline"),
                              dict(mk_runner(AILAB, "ci-runner-1", "idle"), disabled=True)]
        self.candidate_pr_run()
        self.assertTrue(self.scan()["ok"])
        self.assertEqual(self.posted_ids(), [100])


# --- scheduled runs of the default branch (ci-rerun-watchdog-rules.yaml: CIScheduledRun*) -------
PLATFORM = "cchifor/platform"


def mk_sched(rid, conclusion="success", status="completed", completed=NOW - 3600, branch="main",
             event="schedule", wf="ci.yml"):
    return {"id": rid, "path": "%s@refs/heads/%s" % (wf, branch), "event": event, "head_branch": branch,
            "head_sha": "s%d" % rid, "status": status, "conclusion": conclusion,
            "completed_at": ts(completed) if status == "completed" else "0001-01-01T00:00:00Z",
            "html_url": "https://git.chifor.me/%s/actions/runs/%d" % (PLATFORM, rid)}


class ScheduledRuns(Base):
    def setUp(self):
        super().setUp()
        app._SCHEDULED_SHOWN.clear()
        self.gitea.repo_info[PLATFORM] = {"default_branch": "main"}
        self.gitea.workflow_runs[(PLATFORM, "ci.yml")] = []
        self.gitea.workflow_runs[(PLATFORM, "contract.yml")] = []

    def cfg(self, **over):
        over.setdefault("scheduled_workflows", [(PLATFORM, "ci.yml"), (PLATFORM, "contract.yml")])
        return super().cfg(**over)

    @staticmethod
    def w(workflow):
        return {"repo": PLATFORM, "workflow": workflow}

    def verdict(self, workflow):
        """(failed, run id) as published, or None."""
        out = self.metrics.render()
        if 'scheduled_run_failed{repo="%s",workflow="%s"}' % (PLATFORM, workflow) not in out:
            return None
        return self.metrics.get("scheduled_run_failed", self.w(workflow)), self.metrics.get("scheduled_run_id", self.w(workflow))

    def runs(self, workflow="ci.yml"):
        return self.gitea.workflow_runs[(PLATFORM, workflow)]

    def test_the_newest_finished_run_decides_and_a_new_live_one_is_passed_over(self):
        self.runs().extend([mk_sched(300, status="in_progress", conclusion=""),
                            mk_sched(299, "failure", completed=NOW - 600),
                            mk_sched(298, "success", completed=NOW - 86400)])
        self.runs("contract.yml").append(mk_sched(297, "success", completed=NOW - 900, wf="contract.yml"))
        self.assertTrue(self.scan()["ok"])
        self.assertEqual(self.verdict("ci.yml"), (1, 299))
        self.assertEqual(self.metrics.get("scheduled_run_completed_timestamp_seconds", self.w("ci.yml")), NOW - 600)
        self.assertEqual(self.verdict("contract.yml"), (0, 297))
        for wf in ("ci.yml", "contract.yml"):
            self.assertEqual(self.metrics.get("scheduled_run_observed_timestamp_seconds", self.w(wf)), NOW)
            self.assertEqual(self.metrics.get("scheduled_workflow_listed", self.w(wf)), 1)
        out = self.metrics.render()
        self.assertIn('ci_rerun_watchdog_scheduled_run_failed{repo="cchifor/platform",workflow="ci.yml"} 1\n', out)
        self.assertIn('ci_rerun_watchdog_scheduled_run_id{repo="cchifor/platform",workflow="ci.yml"} 299\n', out)

    def test_the_next_green_run_clears_it_on_the_same_series(self):
        self.runs().append(mk_sched(299, "failure", completed=NOW - 600))
        self.scan()
        self.runs().append(mk_sched(310, "success", completed=NOW + 3000))
        self.scan(now=NOW + 3600)
        self.assertEqual(self.verdict("ci.yml"), (0, 310))
        self.assertEqual(self.metrics.render().count('scheduled_run_failed{repo="cchifor/platform",workflow="ci.yml"}'), 1)

    def test_cancelled_is_red_and_skipped_is_passed_over(self):
        self.runs().extend([mk_sched(301, "skipped"), mk_sched(300, "cancelled")])
        self.scan()
        self.assertEqual(self.verdict("ci.yml"), (1, 300))

    def test_a_verdict_behind_a_page_of_skipped_runs_is_found_on_the_next_page(self):
        """Review of #3079: the verdict must not depend on the first page."""
        self.runs().append(mk_sched(200, "failure"))
        self.runs().extend(mk_sched(300 + i, "skipped") for i in range(11))
        self.scan()
        self.assertEqual(self.verdict("ci.yml"), (1, 200))
        pages = [q["page"] for m, p, q in self.gitea.calls if p.endswith("/workflows/ci.yml/runs")]
        self.assertEqual(pages, [1, 2])

    def test_a_search_past_the_page_bound_is_an_error_that_keeps_the_verdict(self):
        self.runs().append(mk_sched(200, "failure"))
        self.scan()
        self.runs().extend(mk_sched(300 + i, "skipped") for i in range(101))  # 10 pages of 10 and more
        self.assertTrue(self.scan(now=NOW + 60)["ok"])
        self.assertEqual(self.verdict("ci.yml"), (1, 200))
        self.assertEqual(self.metrics.get("scheduled_observe_errors_total", self.w("ci.yml")), 1)
        self.assertEqual(self.metrics.get("scheduled_run_observed_timestamp_seconds", self.w("ci.yml")), NOW)

    def test_a_rerun_of_the_red_run_keeps_it_red_until_it_ends(self):
        self.runs().extend([mk_sched(300, "failure"), mk_sched(299, "success")])
        self.scan()
        self.runs()[0].update(status="in_progress", conclusion="")  # the rerun keeps the run's id
        self.scan(now=NOW + 60)
        self.assertEqual(self.verdict("ci.yml"), (1, 300))  # not the green run before it
        self.runs()[0].update(status="completed", conclusion="success", completed_at=ts(NOW + 600))
        self.scan(now=NOW + 660)
        self.assertEqual(self.verdict("ci.yml"), (0, 300))

    def test_a_rerun_below_a_skipped_or_queued_run_keeps_it_red(self):
        """Review of #3079: the shown run need not be the newest run."""
        self.runs().extend([mk_sched(300, "failure"), mk_sched(299, "success")])
        self.scan()
        self.runs()[0].update(status="in_progress", conclusion="")
        self.runs().insert(0, mk_sched(301, "skipped"))
        self.runs().insert(0, mk_sched(302, status="queued", conclusion=""))
        self.scan(now=NOW + 60)
        self.assertEqual(self.verdict("ci.yml"), (1, 300))

    def test_two_live_runs_keep_it_red_until_one_of_them_has_a_verdict(self):
        """Review of #3079: run 300 is rerun while the next night's 301 is live."""
        self.runs().extend([mk_sched(300, "failure"), mk_sched(299, "success")])
        self.scan()
        self.runs()[0].update(status="in_progress", conclusion="")
        self.runs().insert(0, mk_sched(301, status="in_progress", conclusion=""))
        self.scan(now=NOW + 60)
        self.assertEqual(self.verdict("ci.yml"), (1, 300))
        self.runs()[0].update(status="completed", conclusion="success", completed_at=ts(NOW + 600))
        self.scan(now=NOW + 660)
        self.assertEqual(self.verdict("ci.yml"), (0, 301))  # a newer run with a verdict wins

    def test_a_restart_during_a_rerun_keeps_it_red(self):
        """The shown run id is in the state ConfigMap, so a new pod keeps the verdict too."""
        self.runs().extend([mk_sched(300, "failure"), mk_sched(299, "success")])
        self.scan()
        saved = json.loads(self.store.data[app.SCHEDULED_SHOWN_KEY])
        self.assertEqual(saved, {"cchifor/platform:ci.yml": {"id": 300, "failed": 1, "completed": NOW - 3600}})
        app._SCHEDULED_SHOWN.clear()
        self.metrics = app.Metrics()  # a new pod
        self.runs()[0].update(status="in_progress", conclusion="")
        self.scan(now=NOW + 60)
        self.assertEqual(self.verdict("ci.yml"), (1, 300))
        self.assertEqual(self.metrics.get("scheduled_run_completed_timestamp_seconds", self.w("ci.yml")), NOW - 3600)

    def test_the_shown_ids_are_written_on_their_own_and_only_when_they_change(self):
        self.store.seed(runner_seen=seen_lost(), disabled="false")
        self.runs().append(mk_sched(300, "failure"))
        self.scan()
        first = len(self.store.writes)
        self.assertEqual(self.store.data["disabled"], "false")  # an operator's key is kept
        self.assertEqual(json.loads(self.store.data[app.SCHEDULED_SHOWN_KEY])["cchifor/platform:ci.yml"]["id"], 300)
        # The scan's own saves come first and carry no shown ids; the last write adds them.
        self.assertTrue(all(app.SCHEDULED_SHOWN_KEY not in d for _, d in self.store.writes[:-1]))
        self.scan(now=NOW + 60)
        # Unchanged: the second scan makes only its own saves, one write fewer than the first.
        self.assertEqual(len(self.store.writes) - first, first - 1)
        self.assertEqual(json.loads(self.store.data[app.SCHEDULED_SHOWN_KEY])["cchifor/platform:ci.yml"]["id"], 300)

    def test_an_unreadable_shown_record_reads_as_absent(self):
        rec = {"id": 300, "failed": 1, "completed": 5.0}
        raw = json.dumps({"a:x.yml": rec, "b:y.yml": {"id": "300", "failed": 1}, "c:z.yml": {"id": 1, "failed": 2},
                          "d:w.yml": 300})
        self.assertEqual(app._persisted_shown({app.SCHEDULED_SHOWN_KEY: raw}), {"a:x.yml": rec})
        self.assertEqual(app._persisted_shown({app.SCHEDULED_SHOWN_KEY: "{not json"}), {})
        self.assertEqual(app._persisted_shown({app.SCHEDULED_SHOWN_KEY: "[1]"}), {})
        self.assertEqual(app._persisted_shown(None), {})

    def test_a_failed_save_of_the_shown_ids_is_counted_and_the_scan_goes_on(self):
        store = self.store
        real = store.write

        def write(data, rv):
            if app.SCHEDULED_SHOWN_KEY in data:
                raise app.StateError("injected write failure")
            return real(data, rv)
        store.write = write
        self.runs().append(mk_sched(300, "failure"))
        self.assertTrue(self.scan()["ok"])
        self.assertEqual(self.verdict("ci.yml"), (1, 300))
        self.assertEqual(self.metrics.get("scheduled_state_errors_total"), 1)

    def test_a_workflow_with_no_finished_run_has_no_verdict(self):
        self.runs().append(mk_sched(300, status="queued", conclusion=""))
        self.scan()
        self.assertIsNone(self.verdict("ci.yml"))
        self.assertEqual(self.metrics.get("scheduled_run_observed_timestamp_seconds", self.w("ci.yml")), NOW)

    def test_a_history_that_empties_keeps_the_last_verdict(self):
        self.runs().append(mk_sched(299, "failure"))
        self.scan()
        self.runs().clear()  # run retention removed it
        self.scan(now=NOW + 60)
        self.assertEqual(self.verdict("ci.yml"), (1, 299))

    def test_it_asks_for_scheduled_runs_of_the_default_branch(self):
        self.gitea.repo_info[PLATFORM] = {"default_branch": "trunk"}
        self.runs().extend([mk_sched(300, "failure", branch="main"), mk_sched(299, "success", branch="trunk")])
        self.scan()
        calls = [(p, q) for m, p, q in self.gitea.calls if "/actions/workflows/" in p]
        self.assertEqual([p for p, _ in calls], ["/repos/cchifor/platform/actions/workflows/ci.yml/runs",
                                                 "/repos/cchifor/platform/actions/workflows/contract.yml/runs"])
        self.assertEqual({(q["event"], q["branch"], q["page"], q["limit"]) for _, q in calls}, {("schedule", "trunk", 1, 10)})
        self.assertEqual(self.verdict("ci.yml"), (0, 299))
        # The default branch is read once per repo per scan.
        self.assertEqual(sum(1 for m, p, q in self.gitea.calls if p == "/repos/cchifor/platform"), 1)

    def test_the_verdict_reads_only_scheduled_runs_of_that_branch(self):
        runs = [mk_sched(305, "failure", event="push"), mk_sched(304, "failure", branch="feat"),
                mk_sched(303, "success"), "junk", {"id": "x"}]
        self.assertEqual(app.newest_scheduled_verdict(runs, "main")["id"], 303)
        self.assertIsNone(app.newest_scheduled_verdict([], "main"))
        # A live push run is not a re-attempt of the shown run.
        self.assertEqual(app.scheduled_verdict_run([mk_sched(306, status="running", conclusion="", event="push")] + runs,
                                                   "main", shown_id=306)["id"], 303)

    def test_one_unreadable_workflow_does_not_blind_the_other(self):
        """Review of #3079: contract.yml renamed (404) while ci.yml goes from green to red."""
        self.runs().append(mk_sched(299, "success"))
        self.runs("contract.yml").append(mk_sched(297, "failure", wf="contract.yml"))
        self.scan()
        del self.gitea.workflow_runs[(PLATFORM, "contract.yml")]
        self.runs().append(mk_sched(300, "failure"))
        self.candidate_pr_run()
        summary = self.scan(now=NOW + 60)
        self.assertTrue(summary["ok"])
        self.assertEqual(self.posted_ids(), [100])  # the rerun path is untouched
        self.assertEqual(self.verdict("ci.yml"), (1, 300))
        self.assertEqual(self.metrics.get("scheduled_run_observed_timestamp_seconds", self.w("ci.yml")), NOW + 60)
        self.assertEqual(self.verdict("contract.yml"), (1, 297))  # its last values stay
        self.assertEqual(self.metrics.get("scheduled_run_observed_timestamp_seconds", self.w("contract.yml")), NOW)
        self.assertEqual(self.metrics.get("scheduled_observe_errors_total", self.w("contract.yml")), 1)
        self.assertEqual(self.metrics.get("scheduled_observe_errors_total", self.w("ci.yml")), 0)
        self.assertEqual(sum(self.metrics.get("errors_total", {"stage": s}) for s in app.KNOWN_STAGES), 0)

    def test_a_repo_without_a_default_branch_is_an_error_for_its_workflows(self):
        self.gitea.repo_info[PLATFORM] = {"default_branch": ""}
        self.assertTrue(self.scan()["ok"])
        for wf in ("ci.yml", "contract.yml"):
            self.assertEqual(self.metrics.get("scheduled_observe_errors_total", self.w(wf)), 1)
        self.assertNotIn("\nci_rerun_watchdog_scheduled_run_observed_timestamp_seconds{", self.metrics.render())

    def test_the_read_comes_after_the_rerun_path_and_even_after_an_aborted_one(self):
        self.candidate_pr_run()
        self.scan()
        calls = [(m, p) for m, p, _ in self.gitea.calls]
        post = next(i for i, (m, _) in enumerate(calls) if m == "POST")
        sched = [i for i, (m, p) in enumerate(calls) if "/actions/workflows/" in p]
        self.assertLess(post, min(sched))
        self.gitea.fail[("GET", r"/actions/runners$", None)] = 502
        self.assertFalse(self.scan(now=NOW + 60)["ok"])
        self.assertEqual(self.metrics.get("scheduled_run_observed_timestamp_seconds", self.w("ci.yml")), NOW + 60)

    def test_nothing_listed_reads_nothing(self):
        self.scan(cfg=self.cfg(scheduled_workflows=[]))
        self.assertFalse(any("/actions/workflows/" in p or p == "/repos/cchifor/platform" for _, p, _ in self.gitea.calls))
        out = self.metrics.render()
        self.assertNotIn("ci_rerun_watchdog_scheduled_workflow_listed{", out)
        self.assertNotIn("ci_rerun_watchdog_scheduled_run_observed_timestamp_seconds{", out)

    def test_the_listed_and_error_series_exist_from_the_first_scrape(self):
        app.init_metrics(self.metrics, self.cfg())
        out = self.metrics.render()
        for wf in ("ci.yml", "contract.yml"):
            self.assertIn('ci_rerun_watchdog_scheduled_observe_errors_total{repo="cchifor/platform",workflow="%s"} 0\n' % wf, out)
            self.assertIn('ci_rerun_watchdog_scheduled_workflow_listed{repo="cchifor/platform",workflow="%s"} 1\n' % wf, out)


class ScheduledWorkflowsConfig(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(app.parse_scheduled_workflows(" cchifor/platform:ci.yml, cchifor/platform:contract.yml ,,"
                                                       "cchifor/platform:ci.yml"),
                         [("cchifor/platform", "ci.yml"), ("cchifor/platform", "contract.yml")])
        self.assertEqual(app.parse_scheduled_workflows(""), [])

    def test_a_malformed_entry_stops_the_start(self):
        for bad in ("cchifor/platform", "platform:ci.yml", "cchifor/platform:ci", "cchifor/platform:../x.yml",
                    "cchifor/platform:.gitea/workflows/ci.yml"):
            with self.assertRaises(ValueError, msg=bad):
                app.parse_scheduled_workflows(bad)

    def test_from_env(self):
        cfg = app.Config.from_env({"SCHEDULED_WORKFLOWS": "cchifor/platform:ci.yml", "STATE_NAMESPACE": "x"})
        self.assertEqual(cfg.scheduled_workflows, [("cchifor/platform", "ci.yml")])
        self.assertEqual(app.Config.from_env({"STATE_NAMESPACE": "x"}).scheduled_workflows, [])


if __name__ == "__main__":
    unittest.main()
