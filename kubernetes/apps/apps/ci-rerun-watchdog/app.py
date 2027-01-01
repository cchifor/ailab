#!/usr/bin/env python3
"""ci-rerun-watchdog - bounded auto-rerun of Gitea Actions jobs lost with a cloud CI runner.

The cloud CI runners (`cloud-ci-N`, on the cloudlab hosts) power off when cloud-power's Auto OFF is
enabled, and can die under a human at any hour. A job caught on one of them is failed by Gitea's
zombie reaper ~10 min after the runner stops polling (or cancelled by the runner's own drain
deadline just before) and is NEVER re-queued. This service re-runs a run's failed jobs ONCE when - and only when - every failed job in
that run ran on a cloud runner that this service itself watched go offline, and the run is still
the current one for its PR or branch. Everything else is a skip with a named reason.

WHAT IT MUST NOT DO, and the gate that prevents it (2026-09-23 cloud CI runners plan, Phase 3):
  G1  never touch a run-level `cancelled` (cancel-in-progress from a newer push)
  G2  never look further back than LOOKBACK_SECONDS
  G3  never re-run a run twice within the 90-day tombstone retention (live AND shadow ledgers)
  G5  never re-run a genuine failure: every failed/cancelled job must be on a cloud runner whose
      status THIS service saw flip to offline, and the job's end must sit in a bounded window
      around that loss: up to LOSS_REAP_WINDOW_SECONDS after it (the zombie reap lands ~10 min
      later, possibly after the runner is back) and, for a CANCELLED job only, up to
      LOSS_CORRELATION_SECONDS before it (the drain deadline cancels just before the runner
      goes). A failed job that ended before the loss is a genuine failure. A cancelled job that
      is NOT a lost-cloud job blocks the run - `rerun-failed-jobs` replays every failed AND
      cancelled job, so the replay set must be exactly the lost work.
  G6  never re-run a stale head: a pull_request run must match an OPEN PR's head sha (its
      head_branch is empty in the API); a push/schedule/dispatch run must match its branch tip
  G7  never race the concurrency group: no non-terminal sibling (same workflow path, same ref
      family) and no newer sibling run
  caps (per scan, per day, counted separately for the live and shadow ledgers), a `disabled` kill
  switch in the state ConfigMap, DRY_RUN (shadow ledger, `would-rerun` log line, no POST).

FAIL CLOSED. Any API error, incomplete pagination or state-write failure aborts the scan with
`ci_rerun_watchdog_errors_total{stage}` incremented and no further reruns. A reservation is
persisted BEFORE the POST; a POST that times out is `uncertain` and reconciled on later scans
(the run left `failure` -> confirmed; unchanged -> one retry; then `unresolved` + alert). The
service never claims "exactly one successful rerun".

Stdlib only, one file, no image build: the cloud-power shape (python:3.14-slim + this file from a
hash-rolled ConfigMap). Import is side-effect free; everything network-facing starts in main().

ALSO, FOR MONITORING ONLY (2026-12-27): each scan publishes the org runners' Gitea status and the org
job queue as ci_rerun_watchdog_runner_* / *_queued_* gauges (observe_runner_status), because this is
the one service holding a token that may list org runners. The stale-runner alerts in
kubernetes/apps/infrastructure/monitoring/ci-runners-gitea-rules.yaml read them. No rerun gate reads
them, a failure there never aborts a scan, and they are read after the rerun stages (scan()), so their
two paged GETs never delay a rerun decision. Only ORG runners are listed: a repo-scoped or
instance-level runner is invisible here, so a job that only such a runner can take counts as
unschedulable. A paused runner also gets the time this service first saw the pause
(ci_rerun_watchdog_runner_disabled_since_timestamp_seconds), kept in the state ConfigMap across pod
restarts, because Gitea records none; the paused-runner deadline alerts count from it.

AND THE SCHEDULED RUNS (2027-01-01): for each workflow in SCHEDULED_WORKFLOWS, the newest finished
scheduled run on its repo's default branch, as ci_rerun_watchdog_scheduled_run_* gauges keyed by
(repo, workflow) (observe_scheduled_runs). Gitea posts no commit status for a scheduled run, so a red
nightly shows on no PR and no branch; CIScheduledRunFailed (ci-rerun-watchdog-rules.yaml) reads these.
Observation only, like the runner status: read after the rerun stages, each workflow on its own, never
raising into the scan.
"""
import http.client
import json
import logging
import os
import re
import ssl
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("ci-rerun-watchdog")

# ansible/roles/pr_reviewer/defaults/main.yml pr_reviewer_repos - the repos the reviewbots watch.
DEFAULT_REPOS = (
    "cchifor/ailab,cchifor/platform,cchifor/dsh-team-conductor"
)
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
USER_AGENT = "git/2.47.0"  # Cloudflare fronting git.chifor.me 403s default python UAs (code 1010)

# Gitea's GitHub-style run/job status. Anything that is not `completed` is live - including
# values this list does not know, because an unknown status must never read as "safe to touch".
STATUS_DONE = "completed"
TERMINAL_CONCLUSIONS = ("success", "failure", "cancelled", "skipped")
REPLAYED_CONCLUSIONS = ("failure", "cancelled")  # what rerun-failed-jobs replays (+ dependents)


# --- config ---------------------------------------------------------------------------------
class Config:
    """Env-driven settings. Tests construct it directly with keyword overrides."""

    def __init__(self, **overrides):
        self.gitea_url = "http://gitea-http.gitea.svc.cluster.local:3000"
        self.gitea_token = ""
        self.gitea_org = "cchifor"
        self.repos = [r for r in DEFAULT_REPOS.split(",") if r]
        self.scan_interval = 60
        self.lookback_seconds = 7200
        self.loss_correlation_seconds = 180
        # How long after an observed loss a job end still counts as caused by it: the zombie
        # reap at ~10 min, plus two scans of observation lag, plus margin.
        self.loss_reap_window_seconds = 1200
        # Full ledger entries kept per ledger before the oldest settled ones are compacted to
        # tombstones (the ConfigMap has a 1 MiB ceiling).
        self.ledger_full_cap = 500
        self.max_reruns_per_scan = 3
        self.max_reruns_per_day = 20
        self.dry_run = True
        self.state_configmap = "ci-rerun-watchdog-state"
        self.state_namespace = ""
        self.port = 8128
        self.cloud_runner_re = r"^cloud-ci-\d+$"
        self.tombstone_retention_seconds = 90 * 86400
        # A sibling run that turned `cancelled` within this many seconds of our POST is treated as
        # collateral of it (the post-check).
        self.collateral_window_seconds = 120
        # How long after a POST the post-check keeps looking for collateral.
        self.post_check_seconds = 600
        self.max_post_attempts = 2  # first POST + one retry
        self.page_limit = 50
        self.max_pages = 200
        self.http_timeout = 30
        # (repo, workflow file) pairs whose scheduled runs of the default branch are observed
        # (observe_scheduled_runs). Empty: nothing is read.
        self.scheduled_workflows = []
        for k, v in overrides.items():
            if not hasattr(self, k):
                raise TypeError("unknown config key %r" % k)
            setattr(self, k, v)
        self.cloud_re = re.compile(self.cloud_runner_re)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env

        def _int(name, default):
            return int(env.get(name, str(default)))

        def _bool(name, default):
            return env.get(name, "true" if default else "false").strip().lower() in ("1", "true", "yes")

        namespace = env.get("STATE_NAMESPACE", "")
        if not namespace:
            try:
                with open(os.path.join(SA_DIR, "namespace")) as f:
                    namespace = f.read().strip()
            except OSError:
                namespace = ""
        return cls(
            gitea_url=env.get("GITEA_URL", "http://gitea-http.gitea.svc.cluster.local:3000").rstrip("/"),
            gitea_token=env.get("GITEA_TOKEN", ""),
            gitea_org=env.get("GITEA_ORG", "cchifor"),
            repos=[r.strip() for r in env.get("REPOS", DEFAULT_REPOS).split(",") if r.strip()],
            scan_interval=_int("SCAN_INTERVAL", 60),
            lookback_seconds=_int("LOOKBACK_SECONDS", 7200),
            loss_correlation_seconds=_int("LOSS_CORRELATION_SECONDS", 180),
            loss_reap_window_seconds=_int("LOSS_REAP_WINDOW_SECONDS", 1200),
            max_reruns_per_scan=_int("MAX_RERUNS_PER_SCAN", 3),
            max_reruns_per_day=_int("MAX_RERUNS_PER_DAY", 20),
            dry_run=_bool("DRY_RUN", True),
            state_configmap=env.get("STATE_CONFIGMAP", "ci-rerun-watchdog-state"),
            state_namespace=namespace,
            port=_int("PORT", 8128),
            cloud_runner_re=env.get("CLOUD_RUNNER_RE", r"^cloud-ci-\d+$"),
            scheduled_workflows=parse_scheduled_workflows(env.get("SCHEDULED_WORKFLOWS", "")),
        )


_SCHEDULED_ENTRY = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+\.ya?ml)$")


def parse_scheduled_workflows(text):
    """`owner/repo:file.yml,owner/repo:other.yaml` -> [(repo, file), ...]. A malformed entry raises
    ValueError, so a typo stops the pod at start (CIRerunWatchdogMissing) instead of observing less."""
    out = []
    for item in (text or "").split(","):
        item = item.strip()
        if not item:
            continue
        m = _SCHEDULED_ENTRY.match(item)
        if not m:
            raise ValueError("SCHEDULED_WORKFLOWS: %r is not owner/repo:workflow.yml" % item)
        if (m.group(1), m.group(2)) not in out:
            out.append((m.group(1), m.group(2)))
    return out


# --- errors ---------------------------------------------------------------------------------
class ApiError(Exception):
    """A Gitea call failed, answered wrongly, or paginated incompletely. Aborts the scan."""

    def __init__(self, stage, msg, status=None):
        super().__init__(msg)
        self.stage = stage
        self.status = status


class ApiUncertain(ApiError):
    """A POST whose effect is unknown (timeout, connection loss, unexpected status)."""


class TransportError(Exception):
    """The HTTP layer got no status back at all."""


class StateError(Exception):
    """The state ConfigMap could not be read or written."""


class StateConflict(StateError):
    """PUT/POST rejected with 409: somebody else wrote the ConfigMap since we read it."""


# --- time -----------------------------------------------------------------------------------
def parse_ts(value):
    """RFC3339 -> epoch seconds, or None for unset. Gitea renders an unset time as the Go zero
    (0001-01-01T00:00:00Z) and some paths as the Unix epoch; both are 'unset', not 'very old'."""
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("0001-") or value.startswith("1970-01-01"):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


# --- Gitea ----------------------------------------------------------------------------------
class UrllibTransport:
    """(method, path, params, body, timeout) -> (status, headers, bytes). HTTP statuses are
    returned, not raised; only a missing answer raises TransportError."""

    def __init__(self, base_url, token, timeout=30):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def __call__(self, method, path, params=None, body=None, timeout=None):
        url = self.base_url + "/api/v1" + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "token " + self.token,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            # socket.timeout is an OSError; the message never carries the token.
            raise TransportError("%s: %s" % (type(e).__name__, e)) from e


class GiteaApi:
    """Every call returns data or raises ApiError(stage). List calls walk the pages to the
    server's total (failed_runs alone stops at the lookback, by design) and refuse to return a
    set they cannot prove complete."""

    def __init__(self, transport, page_limit=50, max_pages=200, post_timeout=60):
        self.transport = transport
        self.page_limit = page_limit
        self.max_pages = max_pages
        self.post_timeout = post_timeout

    def _get(self, stage, path, params=None):
        try:
            status, headers, raw = self.transport("GET", path, params)
        except TransportError as e:
            raise ApiError(stage, "GET %s: %s" % (path, e))
        if status != 200:
            raise ApiError(stage, "GET %s: HTTP %s" % (path, status), status=status)
        try:
            return json.loads(raw or b"null"), headers
        except ValueError:
            raise ApiError(stage, "GET %s: response is not JSON" % path)

    def _paged(self, stage, path, key, params=None, stop=None, limit=None, max_pages=None):
        """All pages of a list endpoint. `key` names the list inside the JSON object (None for a
        bare list). `stop(chunk)` may end the walk early - that is the CALLER declaring it does
        not need the tail (the runs list bounded by the lookback); without it the walk must
        reach the server's total_count / X-Total-Count or it is an error, because a job list
        with a page missing could hide the non-cloud failed job that G5 exists to catch.
        `limit` and `max_pages` override the instance's page size and page bound for one walk."""
        params = dict(params or {})
        page_limit = limit or self.page_limit
        page_cap = max_pages or self.max_pages
        items, seen_ids, total, page = [], set(), None, 1
        while True:
            params.update({"page": page, "limit": page_limit})
            data, headers = self._get(stage, path, params)
            chunk = data if key is None else (data.get(key) if isinstance(data, dict) else None)
            if not isinstance(chunk, list):
                raise ApiError(stage, "GET %s page %d: no %r list in the response" % (path, page, key or "top-level"))
            if isinstance(data, dict) and isinstance(data.get("total_count"), int):
                total = data["total_count"]
            elif total is None:
                hdr = {k.lower(): v for k, v in headers.items()}.get("x-total-count")
                if hdr is not None and str(hdr).isdigit():
                    total = int(hdr)
            for item in chunk:
                ident = item.get("id") if isinstance(item, dict) else None
                if ident is not None:
                    if ident in seen_ids:
                        continue  # a list that shifted under us between pages
                    seen_ids.add(ident)
                items.append(item)
            if not chunk:
                break
            if stop is not None and stop(chunk):
                return items
            if total is not None and len(items) >= total:
                break
            if total is None and len(chunk) < page_limit:
                break
            page += 1
            if page > page_cap:
                raise ApiError(stage, "GET %s: more than %d pages" % (path, page_cap))
        if total is not None and len(items) < total:
            raise ApiError(stage, "GET %s: incomplete pagination, %d of %d" % (path, len(items), total))
        return items

    def runners(self, org):
        return self._paged("runners", "/orgs/%s/actions/runners" % org, "runners")

    def org_repos(self, org):
        return self._paged("org_repos", "/orgs/%s/repos" % org, None)

    def org_jobs(self, org, status):
        """Every org job in one Gitea status: `queued` (ready, waiting for a runner) or
        `in_progress`. Read for the runner-status gauges only, never for a rerun decision."""
        return self._paged("org_jobs", "/orgs/%s/actions/jobs" % org, "jobs", {"status": status})

    def failed_runs(self, repo, cutoff):
        """Failed runs, newest first, read until a whole page ended before `cutoff`."""

        def old_enough(chunk):
            for run in chunk:
                done = parse_ts(run.get("completed_at")) if isinstance(run, dict) else None
                if done is None or done >= cutoff:
                    return False
            return True

        return self._paged("runs", "/repos/%s/actions/runs" % repo, "workflow_runs",
                           {"status": "failure"}, stop=old_enough)

    def runs_by_sha(self, repo, sha):
        return self._paged("siblings", "/repos/%s/actions/runs" % repo, "workflow_runs", {"head_sha": sha})

    def jobs(self, repo, run_id):
        return self._paged("jobs", "/repos/%s/actions/runs/%s/jobs" % (repo, run_id), "jobs")

    def open_pulls(self, repo):
        return self._paged("pulls", "/repos/%s/pulls" % repo, None, {"state": "open"})

    def default_branch(self, repo):
        """The repo's default branch. Read for the scheduled-run gauges only."""
        data, _headers = self._get("scheduled_runs", "/repos/%s" % repo)
        branch = data.get("default_branch") if isinstance(data, dict) else None
        if not isinstance(branch, str) or not branch:
            raise ApiError("scheduled_runs", "GET /repos/%s: no default_branch" % repo)
        return branch

    def scheduled_runs(self, repo, workflow, branch, stop=None, limit=10, max_pages=10):
        """Scheduled runs of one workflow file on one branch, newest first, walked page by page until
        `stop(chunk)` (observe_scheduled_runs stops at the first page holding a verdict). Past
        `max_pages` pages it is an error, never a shorter history. Gitea 1.26 serves this route and
        honours both filters (an unknown workflow file is a 404); the caller filters again anyway."""
        path = "/repos/%s/actions/workflows/%s/runs" % (repo, urllib.parse.quote(workflow, safe=""))
        return self._paged("scheduled_runs", path, "workflow_runs", {"event": "schedule", "branch": branch},
                           stop=stop, limit=limit, max_pages=max_pages)

    def branch_sha(self, repo, name):
        """Tip sha of a branch, or None when the branch is gone (404)."""
        path = "/repos/%s/branches/%s" % (repo, urllib.parse.quote(name, safe=""))
        try:
            status, _headers, raw = self.transport("GET", path)
        except TransportError as e:
            raise ApiError("branch", "GET %s: %s" % (path, e))
        if status == 404:
            return None
        if status != 200:
            raise ApiError("branch", "GET %s: HTTP %s" % (path, status), status=status)
        try:
            data = json.loads(raw or b"null")
        except ValueError:
            raise ApiError("branch", "GET %s: response is not JSON" % path)
        sha = (data or {}).get("commit", {}).get("id") if isinstance(data, dict) else None
        if not isinstance(sha, str) or not sha:
            raise ApiError("branch", "GET %s: no commit.id" % path)
        return sha

    def rerun_failed_jobs(self, repo, run_id):
        """'confirmed' (201) or 'rejected' (400: the run is not done). Any other answer - or no
        answer - is ApiUncertain: the server may or may not have queued the jobs."""
        path = "/repos/%s/actions/runs/%s/rerun-failed-jobs" % (repo, run_id)
        try:
            status, _headers, _raw = self.transport("POST", path, None, None, self.post_timeout)
        except TransportError as e:
            raise ApiUncertain("rerun_post", "POST %s: %s" % (path, e))
        if status == 201:
            return "confirmed"
        if status == 400:
            return "rejected"
        raise ApiUncertain("rerun_post", "POST %s: HTTP %s" % (path, status), status=status)


# --- state ConfigMap ------------------------------------------------------------------------
class KubeState:
    """The state ConfigMap through the in-cluster API with the projected SA token.
    read() -> (data, resourceVersion|None); write(data, rv) -> new rv (rv None creates)."""

    def __init__(self, namespace, name, host=None, sa_dir=SA_DIR, timeout=15):
        self.namespace = namespace
        self.name = name
        self.host = host or "https://%s:%s" % (
            os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc"),
            os.environ.get("KUBERNETES_SERVICE_PORT", "443"),
        )
        self.sa_dir = sa_dir
        self.timeout = timeout
        self._ctx = None

    def _context(self):
        if self._ctx is None:
            ctx = ssl.create_default_context(cafile=os.path.join(self.sa_dir, "ca.crt"))
            self._ctx = ctx
        return self._ctx

    def _token(self):
        # Re-read per call: the kubelet rotates projected tokens in place.
        with open(os.path.join(self.sa_dir, "token")) as f:
            return f.read().strip()

    def _call(self, method, path, body=None):
        req = urllib.request.Request(
            self.host + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer " + self._token(),
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._context()) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            raise StateError("%s %s: %s: %s" % (method, path, type(e).__name__, e)) from e

    def _path(self, with_name=True):
        p = "/api/v1/namespaces/%s/configmaps" % self.namespace
        return p + "/" + self.name if with_name else p

    def read(self):
        status, raw = self._call("GET", self._path())
        if status == 404:
            return None, None
        if status != 200:
            raise StateError("GET configmap: HTTP %s" % status)
        obj = json.loads(raw)
        return dict(obj.get("data") or {}), obj.get("metadata", {}).get("resourceVersion")

    def write(self, data, rv):
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": self.name,
                "namespace": self.namespace,
                "labels": {"app.kubernetes.io/name": "ci-rerun-watchdog", "app.kubernetes.io/managed-by": "ci-rerun-watchdog"},
            },
            "data": {k: str(v) for k, v in data.items()},
        }
        if rv is None:
            status, raw = self._call("POST", self._path(with_name=False), body)
        else:
            body["metadata"]["resourceVersion"] = str(rv)
            status, raw = self._call("PUT", self._path(), body)
        if status == 409:
            raise StateConflict("configmap write: HTTP 409")
        if status not in (200, 201):
            raise StateError("configmap write: HTTP %s" % status)
        return json.loads(raw).get("metadata", {}).get("resourceVersion")


LEDGERS = ("live", "shadow")
SETTLED_OUTCOMES = ("confirmed", "rejected", "unresolved_acked", "would_rerun")
PENDING_OUTCOMES = ("reserved", "uncertain", "unresolved")


def compact_entry(e):
    # `posts` stays: the day cap counts submissions for 24 h and compaction starts at the 2 h
    # lookback; it is at most max_post_attempts timestamps.
    return {"repo": e.get("repo"), "run_id": e.get("run_id"), "reserved_at": e.get("reserved_at"),
            "outcome": e.get("outcome"), "posts": [t for t in (e.get("posts") or []) if isinstance(t, (int, float))],
            "compact": True}


# Keys an operator writes by `kubectl patch`; a 409 retry takes THEIR fresh values, never ours.
OPERATOR_KEYS = ("disabled", "ack_unresolved_before")


class State:
    """In-memory view of the state ConfigMap: runner observations + the two ledgers."""

    def __init__(self, store):
        self.store = store
        self.data = {}
        self.rv = None
        self.runner_seen = {}
        self.ledgers = {name: [] for name in LEDGERS}

    def load(self):
        try:
            data, rv = self.store.read()
        except StateError as e:
            raise ApiError("state_read", str(e))
        self.data = dict(data or {})
        self.rv = rv
        self.runner_seen = self._json(self.data.get("runner_seen"), dict)
        for name in LEDGERS:
            self.ledgers[name] = [e for e in self._json(self.data.get(name), list) if isinstance(e, dict)]

    @staticmethod
    def _json(raw, kind):
        if not raw:
            return kind()
        try:
            v = json.loads(raw)
        except ValueError:
            log.error("state: unreadable JSON in the ConfigMap, starting that key empty")
            return kind()
        return v if isinstance(v, kind) else kind()

    @property
    def disabled(self):
        return str(self.data.get("disabled", "")).strip().lower() in ("1", "true", "yes")

    @property
    def ack_unresolved_before(self):
        try:
            return float(self.data.get("ack_unresolved_before", ""))
        except ValueError:
            return None

    def save(self):
        body = dict(self.data)
        body["runner_seen"] = json.dumps(self.runner_seen, sort_keys=True)
        for name in LEDGERS:
            body[name] = json.dumps(self.ledgers[name], sort_keys=True)
        try:
            try:
                self.rv = self.store.write(body, self.rv)
            except StateConflict:
                fresh, rv = self.store.read()
                fresh = dict(fresh or {})
                for k in OPERATOR_KEYS:
                    if k in fresh:
                        body[k] = fresh[k]
                        self.data[k] = fresh[k]
                    else:
                        body.pop(k, None)
                        self.data.pop(k, None)
                self.rv = self.store.write(body, rv)  # a second conflict aborts the scan
        except StateError as e:
            raise ApiError("state_write", str(e))
        self.data.update({k: body[k] for k in ("runner_seen",) + LEDGERS})

    # -- ledgers
    def tombstones(self):
        out = set()
        for name in LEDGERS:
            for e in self.ledgers[name]:
                out.add((e.get("repo"), e.get("run_id")))
        return out

    def find(self, ledger, repo, run_id):
        for e in self.ledgers[ledger]:
            if e.get("repo") == repo and e.get("run_id") == run_id:
                return e
        return None

    def reserve(self, ledger, repo, run, ref, now, collateral_of=None):
        entry = {
            "repo": repo,
            "run_id": run["id"],
            "sha": run.get("head_sha"),
            "path": run.get("path"),
            "event": run.get("event"),
            "ref": ref,
            "reserved_at": now,
            "updated_at": now,
            "outcome": "would_rerun" if ledger == "shadow" else "reserved",
            "attempts": 0,
        }
        if collateral_of is not None:
            entry["collateral_of"] = collateral_of
        self.ledgers[ledger].append(entry)
        return entry

    def prune(self, now, retention, lookback=None, full_cap=None):
        """Drop entries past retention; compact settled entries older than the lookback - and
        the oldest settled ones beyond `full_cap` - down to tombstones. A tombstone keeps
        exactly what G3 and the day cap read (repo, run_id, reserved_at, posts) plus the outcome word.
        Pending entries (reserved/uncertain/unresolved) are never compacted: reconcile and the
        alert need them whole."""
        for name in LEDGERS:
            kept = [
                e for e in self.ledgers[name]
                if isinstance(e.get("reserved_at"), (int, float)) and now - e["reserved_at"] <= retention
            ]
            if lookback is not None:
                kept = [compact_entry(e) if e.get("outcome") in SETTLED_OUTCOMES and not e.get("compact")
                        and now - e["reserved_at"] > lookback else e for e in kept]
            if full_cap is not None:
                full = sorted((e for e in kept if not e.get("compact") and e.get("outcome") in SETTLED_OUTCOMES),
                              key=lambda e: e["reserved_at"])
                for e in full[:max(0, len(full) - full_cap)]:
                    kept[kept.index(e)] = compact_entry(e)
            self.ledgers[name] = kept
        self.runner_seen = {
            k: v for k, v in self.runner_seen.items()
            if isinstance(v, dict) and now - max(v.get("last_online_ts") or 0, v.get("last_offline_ts") or 0) <= retention
        }

    def count_recent(self, ledger, now, window):
        return sum(1 for e in self.ledgers[ledger]
                   if isinstance(e.get("reserved_at"), (int, float)) and now - e["reserved_at"] <= window)

    def count_recent_posts(self, ledger, now, window):
        """Submissions (POSTs) in the window, from every entry's durable `posts` list."""
        return sum(1 for e in self.ledgers[ledger]
                   for t in (e.get("posts") or []) if isinstance(t, (int, float)) and now - t <= window)

    def unresolved(self):
        return [e for e in self.ledgers["live"] if e.get("outcome") == "unresolved"]


MAX_LOSSES_KEPT = 5


def observe_runners(state, runners, now):
    """Record a loss on a runner whose status flipped online -> offline under our watch. A runner
    first seen offline gets no loss (nothing we saw correlates with it). A runner that comes
    BACK keeps its losses: a VM that crashed and restarted is a named target, and the zombie
    reap of the job it was running lands ~10 min after the loss - possibly after the restart.
    `lost_at` is the most recent loss, `losses` the last few (a runner flapping inside one
    lookback); the reap window in classify() bounds how long either one stays relevant.

    `disabled_since` is when this service first saw the runner paused in Gitea, which records no
    such time. It stays while the pause lasts (across pod restarts, in the state ConfigMap) and goes
    when the runner is resumed. A pause older than the first scan that saw it reads as that scan's
    time. Monitoring only: no rerun gate reads it."""
    seen = state.runner_seen
    for r in runners:
        if not isinstance(r, dict) or not isinstance(r.get("id"), int):
            continue
        key = str(r["id"])
        entry = seen.get(key)
        if not isinstance(entry, dict):
            entry = {}
        if r.get("disabled") is True:
            if not isinstance(entry.get("disabled_since"), (int, float)):
                entry["disabled_since"] = now
        else:
            entry.pop("disabled_since", None)
        prev = entry.get("status")
        status = str(r.get("status", "")).lower()
        entry["name"] = r.get("name", "")
        if status == "offline":
            entry["last_offline_ts"] = now
            if prev is not None and prev != "offline":
                entry["lost_at"] = now
                losses = [t for t in (entry.get("losses") or []) if isinstance(t, (int, float))]
                entry["losses"] = (losses + [now])[-MAX_LOSSES_KEPT:]
        else:
            entry["last_online_ts"] = now
        entry["status"] = status
        seen[key] = entry


# --- runner status for monitoring -----------------------------------------------------------
# The watchdog already reads the org runner list every scan with the only token on the estate that
# may (org-owner read). These gauges publish that list, and the org's queued and in-progress jobs,
# for the alerts in kubernetes/apps/infrastructure/monitoring/ci-runners-gitea-rules.yaml: a runner
# offline in Gitea while its VM is up, idle while a job it could take waits, paused, or holding one
# job far past the job timeout. Observation only: nothing here feeds a rerun decision, and a failure
# here never aborts the scan (it counts in runner_observe_errors_total and the observed timestamp
# goes stale, which ci-runners-gitea-rules.yaml alerts on).
OBSERVE_STAGES = ("org_jobs", "observe")
RUNNER_GAUGES = ("runner_online", "runner_disabled", "runner_running_jobs",
                 "runner_oldest_running_job_seconds", "runner_eligible_queued_jobs",
                 "runner_disabled_since_timestamp_seconds")


def _runner_labels(runner):
    """A runner's label names. Gitea returns label objects ({id, name, type}); a plain string is
    accepted too."""
    out = set()
    for item in runner.get("labels") or []:
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str) and name:
            out.add(name)
    return out


def _job_labels(job):
    return {x for x in (job.get("labels") or []) if isinstance(x, str) and x}


def runner_status_series(runners, queued, running, now, seen=None):
    """The gauges as {name: [(labels, value), ...]}, for Metrics.replace.

    online mirrors observe_runners: any status but `offline` is online. A job is eligible for a
    runner when the runner carries every one of its runs-on labels, which is how Gitea matches
    them. A queued job is unschedulable when no runner that is online and not paused carries its
    labels. `seen` is the state's runner_seen: a paused runner's `disabled_since` from it is the
    pause-start gauge, which only paused runners have."""
    seen = seen if isinstance(seen, dict) else {}
    runners = [r for r in runners if isinstance(r, dict) and isinstance(r.get("id"), int)
               and isinstance(r.get("name"), str) and r["name"]]
    by_runner = {}
    for j in running:
        if not isinstance(j, dict) or not isinstance(j.get("runner_id"), int) or j["runner_id"] <= 0:
            continue
        started = parse_ts(j.get("started_at"))
        age = max(0.0, now - started) if started is not None else 0.0
        count, oldest = by_runner.get(j["runner_id"], (0, 0.0))
        by_runner[j["runner_id"]] = (count + 1, max(oldest, age))
    queued_labels = [_job_labels(j) for j in queued if isinstance(j, dict)]
    out = {name: [] for name in RUNNER_GAUGES}
    schedulable = []
    for r in runners:
        labels = {"runner": r["name"], "runner_id": str(r["id"])}
        online = str(r.get("status", "")).lower() != "offline"
        disabled = r.get("disabled") is True
        have = _runner_labels(r)
        count, oldest = by_runner.get(r["id"], (0, 0.0))
        out["runner_online"].append((labels, 1 if online else 0))
        out["runner_disabled"].append((labels, 1 if disabled else 0))
        out["runner_running_jobs"].append((labels, count))
        out["runner_oldest_running_job_seconds"].append((labels, round(oldest, 1)))
        out["runner_eligible_queued_jobs"].append((labels, sum(1 for want in queued_labels if want <= have)))
        entry = seen.get(str(r["id"]))
        since = entry.get("disabled_since") if isinstance(entry, dict) else None
        if disabled and isinstance(since, (int, float)):
            out["runner_disabled_since_timestamp_seconds"].append((labels, since))
        if online and not disabled:
            schedulable.append(have)
    created = [parse_ts(j.get("created_at")) for j in queued if isinstance(j, dict)]
    created = [c for c in created if c is not None]
    out["queued_jobs"] = [({}, len(queued_labels))]
    out["unschedulable_queued_jobs"] = [({}, sum(1 for want in queued_labels
                                                 if not any(want <= have for have in schedulable)))]
    out["oldest_queued_job_seconds"] = [({}, round(max(0.0, now - min(created)), 1) if created else 0)]
    out["runners_observed_timestamp_seconds"] = [({}, now)]
    return out


def observe_runner_status(api, cfg, metrics, runners, now, seen=None):
    """Publish runner_status_series for this scan. Never raises: a failure is counted and logged,
    and the previous values stay (their timestamp gauge stops moving, which is what alerts)."""
    try:
        queued = api.org_jobs(cfg.gitea_org, "queued")
        running = api.org_jobs(cfg.gitea_org, "in_progress")
        metrics.replace(runner_status_series(runners, queued, running, now, seen))
    except ApiError as e:
        metrics.inc("runner_observe_errors_total", {"stage": e.stage})
        log.warning("runner status not observed stage=%s error=%s", e.stage, e)
    except Exception as e:  # noqa: BLE001 - monitoring must never take the rerun path down
        metrics.inc("runner_observe_errors_total", {"stage": "observe"})
        log.warning("runner status not observed: %s: %s", type(e).__name__, e)


# --- scheduled runs of the default branch, for monitoring ----------------------------------
# A scheduled run tests the default branch as it stands, and Gitea posts no commit status for it, so a
# red one shows on no PR and no branch. For each (repo, workflow) in SCHEDULED_WORKFLOWS: the newest
# finished scheduled run on the repo's default branch, for CIScheduledRunFailed and
# CIScheduledRunOverdue (ci-rerun-watchdog-rules.yaml). Observation only, as above: read after the rerun
# stages, a failure never aborts the scan.
#
# EACH WORKFLOW ON ITS OWN: every series is keyed by (repo, workflow), and a workflow whose read fails
# keeps its last values and its last observed timestamp, while the others are published (review of
# #3079: one renamed file must not blind the rest). A verdict is never dropped: a read that finds none
# leaves the last one in place, and a walk past the page bound is an error, not a shorter history.
# The run id is a gauge's VALUE, not a label, so a new run moves the same series and no old series
# lingers as red after a green run.
# What a finished run's conclusion says. `skipped` is neither (a run whose every job was skipped), so it
# is passed over, and the run before it stands.
SCHEDULED_VERDICT = {"success": 0, "failure": 1, "cancelled": 1}
# "repo:workflow" -> {"id", "failed", "completed"}: the run whose verdict is published, and that verdict.
# While that run is live again (a rerun keeps the run's id) and no newer run has a verdict, its verdict
# stands, instead of falling back to the run before; a read that finds no verdict publishes it too. Kept
# in memory and in the state ConfigMap under SCHEDULED_SHOWN_KEY, so a new pod publishes it during a
# rerun as well. The key is written on its own (persist_scheduled_shown): a fresh read of the ConfigMap
# plus this key, never the scan's in-memory ledgers.
SCHEDULED_SHOWN_KEY = "scheduled_shown"
_SCHEDULED_SHOWN = {}


def _shown_key(repo, workflow):
    return "%s:%s" % (repo, workflow)


def _scheduled_on(runs, branch):
    return [r for r in runs if isinstance(r, dict) and isinstance(r.get("id"), int)
            and r.get("event") == "schedule" and r.get("head_branch") == branch]


def newest_scheduled_verdict(runs, branch):
    """The newest scheduled run on `branch` that finished success, failure or cancelled, or None.
    A run still live is passed over: the last finished one stands until it ends."""
    best = None
    for run in _scheduled_on(runs, branch):
        if run.get("status") != STATUS_DONE or run.get("conclusion") not in SCHEDULED_VERDICT:
            continue
        if best is None or run["id"] > best["id"]:
            best = run
    return best


def scheduled_verdict_run(runs, branch, shown_id=None):
    """The run whose verdict to publish now, or None to leave the published one as it is: None when
    the run already shown is live again (a rerun) and no newer run has a verdict, whatever newer runs
    are queued, live or skipped; None too when no run has a verdict at all. A newer run with a verdict
    always wins."""
    ours = _scheduled_on(runs, branch)
    best = newest_scheduled_verdict(ours, branch)
    shown = next((r for r in ours if r["id"] == shown_id), None) if shown_id is not None else None
    if shown is not None and shown.get("status") != STATUS_DONE and (best is None or best["id"] < shown["id"]):
        return None
    return best


def observe_scheduled_workflow(api, metrics, repo, workflow, branch, now):
    """Read one workflow and publish its verdict. Raises ApiError; the caller counts it."""
    key = _shown_key(repo, workflow)
    runs = api.scheduled_runs(repo, workflow, branch,
                              stop=lambda chunk: newest_scheduled_verdict(chunk, branch) is not None)
    rec = _SCHEDULED_SHOWN.get(key)
    run = scheduled_verdict_run(runs, branch, rec["id"] if rec else None)
    if run is not None:
        rec = {"id": run["id"], "failed": SCHEDULED_VERDICT[run["conclusion"]],
               "completed": parse_ts(run.get("completed_at"))}
        _SCHEDULED_SHOWN[key] = rec
    labels = {"repo": repo, "workflow": workflow}
    if rec is not None:
        metrics.set("scheduled_run_failed", rec["failed"], labels)
        metrics.set("scheduled_run_id", rec["id"], labels)
        if rec["completed"] is not None:
            metrics.set("scheduled_run_completed_timestamp_seconds", rec["completed"], labels)
    metrics.set("scheduled_run_observed_timestamp_seconds", now, labels)


def _persisted_shown(data):
    """The shown records in the state ConfigMap; an unreadable key or entry reads as absent."""
    raw = (data or {}).get(SCHEDULED_SHOWN_KEY)
    try:
        v = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    out = {}
    for k, rec in (v.items() if isinstance(v, dict) else ()):
        if (isinstance(k, str) and isinstance(rec, dict) and isinstance(rec.get("id"), int)
                and rec.get("failed") in (0, 1)
                and (rec.get("completed") is None or isinstance(rec.get("completed"), (int, float)))):
            out[k] = {"id": rec["id"], "failed": rec["failed"], "completed": rec.get("completed")}
    return out


def persist_scheduled_shown(store, metrics, shown):
    """Write `shown` under SCHEDULED_SHOWN_KEY when the ConfigMap holds something else: a fresh read and
    a write of that read plus this one key, so nothing else the scan holds is written, and an operator's
    keys are kept. A missing ConfigMap (the scan's own save creates it) or a conflict waits for the next
    scan; a failure is counted. Never raises."""
    try:
        data, rv = store.read()
        if data is None or _persisted_shown(data) == shown:
            return
        data = dict(data)
        data[SCHEDULED_SHOWN_KEY] = json.dumps(shown, sort_keys=True)
        store.write(data, rv)
    except Exception as e:  # noqa: BLE001 - StateError, or anything else: the scan goes on
        metrics.inc("scheduled_state_errors_total")
        log.warning("scheduled runs: the shown run ids were not saved: %s: %s", type(e).__name__, e)


def observe_scheduled_runs(api, cfg, metrics, now, store=None, state_data=None):
    """Observe every listed workflow, each on its own, then save the shown run ids. Never raises.
    `state_data` is the state ConfigMap as this scan loaded it: after a restart, the shown ids come
    from it."""
    if not cfg.scheduled_workflows:
        return
    listed = [_shown_key(repo, workflow) for repo, workflow in cfg.scheduled_workflows]
    persisted = _persisted_shown(state_data)
    for key in listed:
        if key not in _SCHEDULED_SHOWN and key in persisted:
            _SCHEDULED_SHOWN[key] = persisted[key]
    branches = {}
    for repo, workflow in cfg.scheduled_workflows:
        labels = {"repo": repo, "workflow": workflow}
        try:
            if repo not in branches:
                branches[repo] = api.default_branch(repo)
            observe_scheduled_workflow(api, metrics, repo, workflow, branches[repo], now)
        except ApiError as e:
            metrics.inc("scheduled_observe_errors_total", labels)
            log.warning("scheduled runs not observed repo=%s workflow=%s error=%s", repo, workflow, e)
        except Exception as e:  # noqa: BLE001 - monitoring must never take the rerun path down
            metrics.inc("scheduled_observe_errors_total", labels)
            log.warning("scheduled runs not observed repo=%s workflow=%s: %s: %s",
                        repo, workflow, type(e).__name__, e)
    if store is not None:
        shown = {k: _SCHEDULED_SHOWN[k] for k in listed if k in _SCHEDULED_SHOWN}
        if shown != persisted:
            persist_scheduled_shown(store, metrics, shown)


# --- metrics --------------------------------------------------------------------------------
METRIC_HELP = {
    "reruns_total": ("counter", "Rerun decisions taken, by repo and mode (live|dry_run)."),
    "candidates": ("gauge", "Runs that passed every gate in the last scan, by repo."),
    "skipped_total": ("counter", "Runs skipped, by repo and reason."),
    "last_scan_timestamp_seconds": ("gauge", "Unix time of the last FULLY successful scan."),
    "errors_total": ("counter", "Scans aborted, by stage."),
    "collateral_cancel_total": ("counter", "Sibling runs cancelled within the collateral window of our POST."),
    "unresolved": ("gauge", "Live reservations whose POST outcome is still unknown after retries."),
    "dry_run": ("gauge", "1 when DRY_RUN (shadow ledger, no POST)."),
    "disabled": ("gauge", "1 when the state ConfigMap's kill switch is on."),
    "reruns_last_24h": ("gauge", "Submissions in the last 24h by mode: live POSTs (retries included), dry_run reservations - what the day cap counts."),
    "unlisted_repos": ("gauge", "Org repos with Actions that are not in REPOS."),
    "scans_total": ("counter", "Scans attempted."),
    # Runner status for monitoring (observe_runner_status). The rerun gates never read these.
    "runner_online": ("gauge", "1 when Gitea reports the org runner online (it polled within the last minute), by runner name and id."),
    "runner_disabled": ("gauge", "1 when the org runner is paused in Gitea (disabled: it is handed no new job)."),
    "runner_running_jobs": ("gauge", "Org jobs in progress on the runner."),
    "runner_oldest_running_job_seconds": ("gauge", "How long the runner's oldest in-progress job has been running (0 when it runs none)."),
    "runner_eligible_queued_jobs": ("gauge", "Queued org jobs whose runs-on labels the runner carries, so Gitea could hand it them."),
    "queued_jobs": ("gauge", "Org jobs waiting for a runner (Gitea status queued)."),
    "unschedulable_queued_jobs": ("gauge", "Queued org jobs that no online, enabled ORG runner carries the labels for. Repo-scoped and instance-level runners are not in the org list, so a job only such a runner can take counts here."),
    "oldest_queued_job_seconds": ("gauge", "Age of the oldest queued org job since it was created (0 when none). A job that first waited on `needs:` counts from creation, so this overstates its wait for a runner."),
    "runners_observed_timestamp_seconds": ("gauge", "Unix time of the last complete runner and job observation."),
    "runner_observe_errors_total": ("counter", "Runner-status observations that failed, by stage. The scan itself goes on."),
    "runner_disabled_since_timestamp_seconds": ("gauge", "Unix time this service first saw the paused org runner paused (Gitea records none; kept across restarts in the state ConfigMap). Only paused runners have one."),
    # Scheduled runs of the default branch (observe_scheduled_runs). The rerun gates never read these.
    "scheduled_workflow_listed": ("gauge", "1 for each workflow in SCHEDULED_WORKFLOWS, by repo and workflow: its scheduled runs of the default branch are observed."),
    "scheduled_run_failed": ("gauge", "1 when the newest finished scheduled run of the listed workflow on its repo's default branch ended failure or cancelled, 0 when it succeeded (skipped runs are passed over; a live rerun of it leaves the verdict), by repo and workflow."),
    "scheduled_run_id": ("gauge", "The Gitea run id of the run scheduled_run_failed reads, by repo and workflow."),
    "scheduled_run_completed_timestamp_seconds": ("gauge", "Unix time that run completed, by repo and workflow."),
    "scheduled_run_observed_timestamp_seconds": ("gauge", "Unix time of the last complete read of the workflow's scheduled runs, by repo and workflow."),
    "scheduled_observe_errors_total": ("counter", "Reads of a workflow's scheduled runs that failed, by repo and workflow. The scan itself goes on."),
    "scheduled_state_errors_total": ("counter", "Saves of the shown scheduled run ids to the state ConfigMap that failed; the next scan tries again."),
}
PREFIX = "ci_rerun_watchdog_"


def _esc(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._values = {}  # (name, ((k, v), ...)) -> float

    @staticmethod
    def _key(name, labels):
        return name, tuple(sorted((labels or {}).items()))

    def inc(self, name, labels=None, by=1):
        with self._lock:
            k = self._key(name, labels)
            self._values[k] = self._values.get(k, 0) + by

    def set(self, name, value, labels=None):
        with self._lock:
            self._values[self._key(name, labels)] = value

    def clear(self, name):
        with self._lock:
            for k in [k for k in self._values if k[0] == name]:
                del self._values[k]

    def replace(self, series):
        """Swap every series of each named metric for the given ones, under one lock, so a scrape
        never sees a metric half rebuilt: a series missing from one scrape is a stale marker in
        Prometheus and would restart every `for:` clock that reads it.
        `series` maps a name to a list of (labels, value)."""
        with self._lock:
            for name in series:
                for k in [k for k in self._values if k[0] == name]:
                    del self._values[k]
            for name, items in series.items():
                for labels, value in items:
                    self._values[self._key(name, labels)] = value

    def touch(self, name, labels=None):
        """Publish a 0 for a series that has not happened yet, so Prometheus's first sample is
        0 and increase() sees the first event instead of a series that appears at 1."""
        with self._lock:
            self._values.setdefault(self._key(name, labels), 0)

    def get(self, name, labels=None):
        with self._lock:
            return self._values.get(self._key(name, labels), 0)

    def render(self):
        with self._lock:
            snapshot = sorted(self._values.items())
        lines = []
        for name, (kind, help_text) in METRIC_HELP.items():
            lines.append("# HELP %s%s %s" % (PREFIX, name, help_text))
            lines.append("# TYPE %s%s %s" % (PREFIX, name, kind))
            for (n, labels), value in snapshot:
                if n != name:
                    continue
                lab = ",".join('%s="%s"' % (k, _esc(v)) for k, v in labels)
                lines.append("%s%s%s %s" % (PREFIX, name, "{%s}" % lab if lab else "", _num(value)))
        return "\n".join(lines) + "\n"


def _num(v):
    return repr(float(v)) if isinstance(v, float) and not float(v).is_integer() else str(int(v))


METRICS = Metrics()
KNOWN_STAGES = ("runners", "org_repos", "runs", "jobs", "pulls", "branch", "siblings",
                "state_read", "state_write", "scan")


def init_metrics(metrics, cfg):
    """Every series an alert reads exists at 0 from the first scrape."""
    for stage in KNOWN_STAGES:
        metrics.touch("errors_total", {"stage": stage})
    for name in ("collateral_cancel_total", "unresolved", "scans_total", "unlisted_repos"):
        metrics.touch(name)
    for stage in OBSERVE_STAGES:
        metrics.touch("runner_observe_errors_total", {"stage": stage})
    for repo, workflow in cfg.scheduled_workflows:
        metrics.touch("scheduled_observe_errors_total", {"repo": repo, "workflow": workflow})
        metrics.set("scheduled_workflow_listed", 1, {"repo": repo, "workflow": workflow})
    if cfg.scheduled_workflows:
        metrics.touch("scheduled_state_errors_total")
    for repo in cfg.repos:
        for mode in ("live", "dry_run"):
            metrics.touch("reruns_total", {"repo": repo, "mode": mode})


# --- selection ------------------------------------------------------------------------------
class Ctx:
    """Everything the pure gates need, gathered once per scan."""

    def __init__(self, now, cfg, cloud, runner_seen, tombstones, repo=""):
        self.now = now
        self.cfg = cfg
        self.cutoff = now - cfg.lookback_seconds
        self.cloud = cloud  # runner_id (int) -> name
        self.runner_seen = runner_seen
        self.tombstones = tombstones  # {(repo, run_id)} over BOTH ledgers
        self.repo = repo  # the repo whose runs are being classified


def ref_family(event):
    """Which concurrency group family a run belongs to: PR events run on refs/pull/N/*, every
    other event on the branch ref, so a push run and a pull_request run of the same workflow and
    sha are NOT siblings."""
    return "pr" if str(event or "").startswith("pull_request") else "branch"


def is_live(run):
    return str(run.get("status", "")) != STATUS_DONE


def pre_classify(run, ctx):
    """G1-G3: the gates that need nothing but the run itself."""
    if not isinstance(run, dict) or not isinstance(run.get("id"), int):
        return "skip", "malformed_run"
    if is_live(run):
        return "skip", "run_live"
    if run.get("conclusion") == "cancelled":
        return "skip", "run_cancelled"  # G1: cancel-in-progress is somebody else's decision
    if run.get("conclusion") != "failure":
        return "skip", "not_failure"
    done = parse_ts(run.get("completed_at"))
    if done is None:
        return "skip", "completed_at_unset"
    if done < ctx.cutoff:
        return "skip", "outside_lookback"  # G2
    if (ctx.repo, run["id"]) in ctx.tombstones:
        return "skip", "tombstone"  # G3
    return "candidate", "pre"


def classify(run, jobs, ctx):
    """G1-G5 -> ('candidate', 'lost_cloud_jobs') or ('skip', reason). Pure: no I/O."""
    verdict, reason = pre_classify(run, ctx)
    if verdict != "candidate":
        return verdict, reason
    if not isinstance(jobs, list):
        return "skip", "jobs_unavailable"
    replayed = [j for j in jobs if isinstance(j, dict) and j.get("conclusion") in REPLAYED_CONCLUSIONS]
    if not replayed:
        return "skip", "no_failed_jobs"
    if any(is_live(j) for j in jobs if isinstance(j, dict)):
        return "skip", "job_live"
    for job in replayed:
        rid = job.get("runner_id")
        if not isinstance(rid, int) or rid not in ctx.cloud:
            # Includes runner_id 0 (never assigned / runner deleted) and every ailab runner. One
            # non-cloud replayed job makes the whole run ineligible: rerun-failed-jobs would
            # replay it too, and that is a genuine failure being retried for free.
            return "skip", "job_not_cloud"
        losses = runner_losses(ctx.runner_seen.get(str(rid)))
        if not losses:
            return "skip", "runner_not_lost"  # never seen going offline by us
        done = parse_ts(job.get("completed_at"))
        if done is None:
            return "skip", "job_completed_at_unset"
        if not loss_correlated(done, job.get("conclusion"), losses, ctx.cfg):
            return "skip", "loss_uncorrelated"
    return "candidate", "lost_cloud_jobs"


def runner_losses(seen):
    """Every loss recorded for a runner (most recent `lost_at` + the short `losses` history)."""
    if not isinstance(seen, dict):
        return []
    losses = [t for t in (seen.get("losses") or []) if isinstance(t, (int, float))]
    if isinstance(seen.get("lost_at"), (int, float)) and seen["lost_at"] not in losses:
        losses.append(seen["lost_at"])
    return losses


def loss_correlated(done, conclusion, losses, cfg):
    """A job end is caused by a loss when it sits in [loss - before, loss + reap] for some
    recorded loss. `before` is LOSS_CORRELATION_SECONDS for a CANCELLED job only: the drain
    deadline cancels the job just before the runner goes. A FAILED job that ended before the
    loss is a genuine failure - the zombie reap always lands after the loss, and a runner that
    is still up never fails a job because of it. The upper bound is what makes a loss hours ago
    irrelevant to a failure now, even though the loss is never erased."""
    before = cfg.loss_correlation_seconds if conclusion == "cancelled" else 0
    return any(loss - before <= done <= loss + cfg.loss_reap_window_seconds for loss in losses)


def head_check(api, repo, run):
    """G6 -> ('ok', ref) with ref = {kind: pr, number, head_sha} | {kind: branch, name, head_sha},
    or ('skip', reason)."""
    sha = run.get("head_sha")
    if not isinstance(sha, str) or not sha:
        return "skip", "no_sha"
    if ref_family(run.get("event")) == "pr":
        for pr in api.open_pulls(repo):
            head = (pr.get("head") or {}) if isinstance(pr, dict) else {}
            if head.get("sha") == sha and isinstance(pr.get("number"), int):
                return "ok", {"kind": "pr", "number": pr["number"], "head_sha": sha}
        return "skip", "pr_not_open"
    branch = run.get("head_branch")
    if not isinstance(branch, str) or not branch:
        return "skip", "no_ref"  # AGit / detached: nothing to be current against
    tip = api.branch_sha(repo, branch)
    if tip is None:
        return "skip", "branch_gone"
    if tip != sha:
        return "skip", "branch_moved"
    return "ok", {"kind": "branch", "name": branch, "head_sha": sha}


def sibling_check(api, repo, run):
    """G7: nothing live and nothing newer in the same concurrency group."""
    family = ref_family(run.get("event"))
    for s in api.runs_by_sha(repo, run.get("head_sha")):
        if not isinstance(s, dict) or s.get("id") == run.get("id"):
            continue
        if s.get("path") != run.get("path") or ref_family(s.get("event")) != family:
            continue
        if is_live(s):
            return "skip", "sibling_live"
        if isinstance(s.get("id"), int) and s["id"] > run["id"]:
            return "skip", "superseded"
    return "ok", None


def current_head_gates(api, repo, run):
    verdict, ref = head_check(api, repo, run)
    if verdict != "ok":
        return verdict, ref
    verdict, reason = sibling_check(api, repo, run)
    if verdict != "ok":
        return verdict, reason
    return "ok", ref


def current_head_sha(api, repo, ref):
    """Where the PR/branch of a ledger entry points now; None when it is gone/closed."""
    if ref.get("kind") == "pr":
        for pr in api.open_pulls(repo):
            if isinstance(pr, dict) and pr.get("number") == ref.get("number"):
                return (pr.get("head") or {}).get("sha")
        return None
    if ref.get("kind") == "branch" and ref.get("name"):
        return api.branch_sha(repo, ref["name"])
    return None


# --- the scan -------------------------------------------------------------------------------
class Budget:
    """Per-scan and per-day submission caps. The day count is rebuilt from what was actually
    SUBMITTED in the last 24 h - every POST, retries included, from the durable `posts` lists -
    not from reservations, which would let each recent reservation retry for free. The shadow
    ledger never POSTs, so there the reservations themselves are the submissions."""

    def __init__(self, cfg, state, ledger, now):
        self.cfg = cfg
        self.ledger = ledger
        self.this_scan = 0
        if ledger == "live":
            self.today = state.count_recent_posts(ledger, now, 86400)
        else:
            self.today = state.count_recent(ledger, now, 86400)

    def check(self):
        if self.this_scan >= self.cfg.max_reruns_per_scan:
            return "cap_scan"
        if self.today >= self.cfg.max_reruns_per_day:
            return "cap_day"
        return None

    def take(self):
        self.this_scan += 1
        self.today += 1


class Scan:
    def __init__(self, api, state, cfg, now, metrics, summary):
        self.api = api
        self.state = state
        self.cfg = cfg
        self.now = now
        self.metrics = metrics
        self.summary = summary
        self.mode = "shadow" if cfg.dry_run else "live"
        self.mode_label = "dry_run" if cfg.dry_run else "live"
        self.budget = None
        self.skip_keys = set()
        self.halted = False  # the kill switch appeared mid-scan: no further submissions
        self.runners = None  # the org runner list, once read; scan() observes it after the rerun path

    def skip(self, repo, run, reason, gate=""):
        self.metrics.inc("skipped_total", {"repo": repo, "reason": reason})
        self.summary["skipped"][reason] = self.summary["skipped"].get(reason, 0) + 1
        # The same stale failed run is re-evaluated every scan; the metric counts every time,
        # the log line is written once per (run, reason) so the log stays grep-able.
        field = (lambda k: run.get(k)) if isinstance(run, dict) else (lambda k: None)  # malformed_run
        key = (repo, field("id"))
        self.skip_keys.add(key)
        if _LOGGED_SKIPS.get(key) != reason:
            _LOGGED_SKIPS[key] = reason
            log.info("skip repo=%s run=%s gate=%s reason=%s sha=%s event=%s path=%s",
                     repo, field("id"), gate, reason, field("head_sha"), field("event"), field("path"))

    def act(self, repo, run, ref, collateral_of=None):
        """Reserve, then (live only) re-check the head and POST. The reservation is persisted
        BEFORE the POST so a crash in between leaves a `reserved` entry for reconcile, never a
        second rerun of the same run."""
        if self.halted:
            self.skip(repo, run, "disabled", "kill")
            return None
        cap = self.budget.check()
        if cap:
            self.skip(repo, run, cap, "cap")
            return None
        self.budget.take()
        entry = self.state.reserve(self.mode, repo, run, ref, self.now, collateral_of=collateral_of)
        self.state.save()
        if self.state.disabled:
            # The reservation's 409 merge imported an operator patch of `disabled` that landed
            # after this scan's kill-switch check. Honour it now and submit nothing else.
            entry.update({"outcome": "rejected", "reason": "disabled", "updated_at": self.now})
            self.state.save()
            self.halted = True
            log.warning("rerun repo=%s run=%s outcome=rejected reason=disabled (kill switch imported during the reservation)",
                        repo, run["id"])
            return entry
        self.metrics.inc("reruns_total", {"repo": repo, "mode": self.mode_label})
        self.summary["reruns"].append({"repo": repo, "run_id": run["id"], "mode": self.mode_label})
        if self.cfg.dry_run:
            log.info("would-rerun repo=%s run=%s sha=%s event=%s path=%s ref=%s%s", repo, run["id"],
                     run.get("head_sha"), run.get("event"), run.get("path"), _ref_str(ref),
                     " collateral_of=%s" % collateral_of if collateral_of else "")
            return entry
        # Shrink the check->POST race: the head may have moved while earlier candidates were handled.
        verdict, info = current_head_gates(self.api, repo, run)
        if verdict != "ok":
            entry.update({"outcome": "rejected", "reason": info, "updated_at": self.now})
            self.state.save()
            log.info("rerun repo=%s run=%s outcome=rejected reason=%s", repo, run["id"], info)
            return entry
        self.post(repo, run["id"], entry)
        return entry

    def post(self, repo, run_id, entry):
        """The attempt is persisted BEFORE the POST: if the outcome write after it fails, the
        ConfigMap already says an attempt was made, so reconcile can never exceed
        max_post_attempts by re-counting a POST it cannot see. A failed pre-POST write aborts
        the scan with no POST at all. `posts` is the durable record the day cap is rebuilt
        from (every submission, retries included); `attempts` is what max_post_attempts reads.
        Both initial submissions and reconcile retries come through here, so this is the one
        place the kill switch is re-read after the write that precedes a POST."""
        prev_attempts = int(entry.get("attempts") or 0)
        entry["attempts"] = prev_attempts + 1
        entry["posted_at"] = self.now
        entry["updated_at"] = self.now
        entry["posts"] = [t for t in (entry.get("posts") or []) if isinstance(t, (int, float))] + [self.now]
        self.state.save()
        if self.state.disabled:
            # That save's 409 merge imported an operator patch of `disabled`: the attempt was
            # persisted but nothing was submitted, so take it back and stop the scan's submissions.
            entry.update({"attempts": prev_attempts, "posts": entry["posts"][:-1], "outcome": "rejected",
                          "reason": "disabled", "updated_at": self.now})
            entry.pop("posted_at", None)
            self.state.save()
            self.halted = True
            log.warning("rerun repo=%s run=%s outcome=rejected reason=disabled (kill switch imported before the POST)",
                        repo, run_id)
            return
        try:
            outcome = self.api.rerun_failed_jobs(repo, run_id)
            entry["outcome"] = outcome
            entry.pop("reason", None)
        except ApiUncertain as e:
            entry["outcome"] = "uncertain"
            entry["reason"] = str(e)
        self.state.save()
        log.info("rerun repo=%s run=%s outcome=%s attempt=%d%s", repo, run_id, entry["outcome"],
                 entry["attempts"], " detail=%s" % entry["reason"] if entry.get("reason") else "")

    def run_by_id(self, repo, entry):
        for r in self.api.runs_by_sha(repo, entry.get("sha")):
            if isinstance(r, dict) and r.get("id") == entry.get("run_id"):
                return r
        return None

    def reconcile(self):
        """Live entries whose POST outcome is unknown: `reserved` (crashed between the
        reservation and the outcome write) or `uncertain` (timeout / odd status)."""
        for entry in list(self.state.ledgers["live"]):
            if entry.get("outcome") not in ("reserved", "uncertain"):
                continue
            repo = entry.get("repo")
            run = self.run_by_id(repo, entry)
            if run is None:
                entry.update({"outcome": "unresolved", "reason": "run_not_found", "updated_at": self.now})
                self.state.save()
                log.error("reconcile repo=%s run=%s outcome=unresolved reason=run_not_found", repo, entry.get("run_id"))
                continue
            if is_live(run) or run.get("conclusion") != "failure":
                # It left `failure`: the rerun is (or was) in flight. Only the RUN's state says
                # so, never the POST's answer - the plan's "never claim exactly one".
                entry.update({"outcome": "confirmed", "updated_at": self.now})
                entry.pop("reason", None)
                self.state.save()
                log.info("reconcile repo=%s run=%s outcome=confirmed", repo, run["id"])
                continue
            if int(entry.get("attempts") or 0) >= self.cfg.max_post_attempts:
                entry.update({"outcome": "unresolved", "updated_at": self.now})
                self.state.save()
                log.error("reconcile repo=%s run=%s outcome=unresolved attempts=%s", repo, run["id"], entry.get("attempts"))
                continue
            verdict, info = current_head_gates(self.api, repo, run)
            if verdict != "ok":
                entry.update({"outcome": "rejected", "reason": info, "updated_at": self.now})
                self.state.save()
                log.info("reconcile repo=%s run=%s outcome=rejected reason=%s", repo, run["id"], info)
                continue
            # A retry is a submission like any other: it shares this scan's budget with fresh
            # candidates and stops with the kill switch. A deferred retry stays `uncertain`
            # and is looked at again next scan.
            if self.halted or self.state.disabled:
                log.info("reconcile repo=%s run=%s retry deferred reason=disabled", repo, run["id"])
                continue
            cap = self.budget.check()
            if cap:
                self.metrics.inc("skipped_total", {"repo": repo, "reason": cap})
                log.info("reconcile repo=%s run=%s retry deferred reason=%s", repo, run["id"], cap)
                continue
            self.budget.take()
            self.post(repo, run["id"], entry)

    def post_check(self):
        """A sibling run for a NEWER sha of the same PR/branch that turned `cancelled` within
        the collateral window of our POST was most likely cancelled by the jobs we queued
        (concurrency group cancel-in-progress). Count it, alert, and rerun THAT run once - it is
        the current head, so replaying its cancelled jobs is safe."""
        for entry in list(self.state.ledgers["live"]):
            if entry.get("outcome") not in ("confirmed", "uncertain", "unresolved") or entry.get("post_checked"):
                continue
            posted_at = entry.get("posted_at")
            if not isinstance(posted_at, (int, float)):
                continue
            repo, ref = entry.get("repo"), entry.get("ref") or {}
            if self.now - posted_at > self.cfg.post_check_seconds:
                entry["post_checked"] = True
                continue
            head = current_head_sha(self.api, repo, ref)
            if head is None:
                entry["post_checked"] = True  # closed or gone: nothing of ours can be cancelling anything
                continue
            if head == entry.get("sha"):
                continue  # no newer sha yet; keep looking until the window closes
            family = ref_family(entry.get("event"))
            for s in self.api.runs_by_sha(repo, head):
                if not isinstance(s, dict) or not isinstance(s.get("id"), int):
                    continue
                if s.get("path") != entry.get("path") or ref_family(s.get("event")) != family:
                    continue
                if s["id"] <= entry.get("run_id", 0) or is_live(s) or s.get("conclusion") != "cancelled":
                    continue
                done = parse_ts(s.get("completed_at"))
                if done is None or abs(done - posted_at) > self.cfg.collateral_window_seconds:
                    continue
                self.metrics.inc("collateral_cancel_total")
                self.summary["collateral"].append({"repo": repo, "run_id": s["id"], "caused_by": entry.get("run_id")})
                log.error("collateral_cancel repo=%s run=%s cancelled_by_rerun_of=%s sha=%s", repo, s["id"], entry.get("run_id"), head)
                entry["post_checked"] = True
                if (repo, s["id"]) in self.state.tombstones():
                    self.skip(repo, s, "tombstone", "G3")
                    continue
                new_ref = dict(ref, head_sha=head)
                self.act(repo, s, new_ref, collateral_of=entry.get("run_id"))

    def run(self):
        api, state, cfg, now, metrics = self.api, self.state, self.cfg, self.now, self.metrics
        state.load()
        runners = self.runners = api.runners(cfg.gitea_org)
        cloud = {r["id"]: r["name"] for r in runners
                 if isinstance(r, dict) and isinstance(r.get("id"), int)
                 and isinstance(r.get("name"), str) and cfg.cloud_re.match(r["name"])}
        observe_runners(state, runners, now)
        state.prune(now, cfg.tombstone_retention_seconds, cfg.lookback_seconds, cfg.ledger_full_cap)
        # Acknowledged unresolved entries leave the gauge (operator: ack_unresolved_before=<epoch>).
        ack = state.ack_unresolved_before
        if ack is not None:
            for e in state.unresolved():
                if (e.get("updated_at") or 0) <= ack:
                    e["outcome"] = "unresolved_acked"
        state.save()  # the lost_at stamps must land even if a later stage fails
        self.summary["cloud_runners"] = sorted(cloud.values())

        listed = set(cfg.repos)
        # Archived repos are read-only and run no Actions, so they are never "unlisted" (the AgentForge
        # repos were archived, then dropped from REPOS, on 2026-10-31).
        unlisted = sorted(r.get("full_name") for r in api.org_repos(cfg.gitea_org)
                          if isinstance(r, dict) and r.get("has_actions") and not r.get("archived")
                          and r.get("full_name") not in listed)
        metrics.set("unlisted_repos", len(unlisted))
        if unlisted != _LAST_UNLISTED.get("repos"):
            _LAST_UNLISTED["repos"] = unlisted
            log.info("unlisted repos with Actions: %s", ",".join(unlisted) or "-")
        self.summary["unlisted_repos"] = unlisted

        metrics.set("dry_run", 1 if cfg.dry_run else 0)
        metrics.set("disabled", 1 if state.disabled else 0)
        metrics.clear("candidates")
        for repo in cfg.repos:
            metrics.set("candidates", 0, {"repo": repo})
        if state.disabled:
            self.summary["disabled"] = True
            log.warning("disabled: the state ConfigMap kill switch is on; observing only")
            self.finish()
            return
        self.budget = Budget(cfg, state, self.mode, now)
        if not cfg.dry_run:
            self.reconcile()
            self.post_check()
        ctx = Ctx(now, cfg, cloud, state.runner_seen, state.tombstones())
        for repo in cfg.repos:
            ctx.repo = repo
            candidates = 0
            for run in api.failed_runs(repo, ctx.cutoff):
                verdict, reason = pre_classify(run, ctx)
                if verdict != "candidate":
                    self.skip(repo, run, reason, _gate_of(reason))
                    continue
                jobs = api.jobs(repo, run["id"])
                verdict, reason = classify(run, jobs, ctx)
                if verdict != "candidate":
                    self.skip(repo, run, reason, _gate_of(reason))
                    continue
                verdict, info = current_head_gates(api, repo, run)
                if verdict != "ok":
                    self.skip(repo, run, info, _gate_of(info))
                    continue
                candidates += 1
                ctx.tombstones.add((repo, run["id"]))  # dedupe within this scan too
                self.act(repo, run, info)
            metrics.set("candidates", candidates, {"repo": repo})
            self.summary["candidates"][repo] = candidates
        self.finish()

    def finish(self):
        state, metrics, now = self.state, self.metrics, self.now
        state.save()
        for key in [k for k in _LOGGED_SKIPS if k not in self.skip_keys]:
            del _LOGGED_SKIPS[key]  # bounded to the runs the last scan saw
        metrics.set("unresolved", len(state.unresolved()))
        metrics.set("reruns_last_24h", state.count_recent_posts("live", now, 86400), {"mode": "live"})
        metrics.set("reruns_last_24h", state.count_recent("shadow", now, 86400), {"mode": "dry_run"})


_LOGGED_SKIPS = {}
_LAST_UNLISTED = {}
_GATES = {
    "run_live": "G1", "run_cancelled": "G1", "not_failure": "G1", "completed_at_unset": "G2",
    "outside_lookback": "G2", "tombstone": "G3", "no_failed_jobs": "G5", "job_live": "G5",
    "job_not_cloud": "G5", "runner_not_lost": "G5", "job_completed_at_unset": "G5",
    "loss_uncorrelated": "G5", "jobs_unavailable": "G5", "no_sha": "G6", "pr_not_open": "G6",
    "no_ref": "G6", "branch_gone": "G6", "branch_moved": "G6", "sibling_live": "G7",
    "superseded": "G7", "cap_scan": "cap", "cap_day": "cap", "malformed_run": "G1", "disabled": "kill",
}


def _gate_of(reason):
    return _GATES.get(reason, "?")


def _ref_str(ref):
    if not isinstance(ref, dict):
        return "-"
    if ref.get("kind") == "pr":
        return "pr#%s" % ref.get("number")
    return "branch:%s" % ref.get("name")


def scan(api, store, cfg, now=None, metrics=None):
    """One scan. Returns a summary dict; `ok` is False when a stage aborted it (the stage is
    counted in errors_total and named in `errors`)."""
    now = time.time() if now is None else now
    metrics = METRICS if metrics is None else metrics
    summary = {"ok": False, "reruns": [], "skipped": {}, "candidates": {}, "collateral": [],
               "errors": [], "disabled": False}
    init_metrics(metrics, cfg)
    metrics.inc("scans_total")
    state = State(store)
    sc = Scan(api, state, cfg, now, metrics, summary)
    try:
        sc.run()
    except ApiError as e:
        metrics.inc("errors_total", {"stage": e.stage})
        summary["errors"].append("%s: %s" % (e.stage, e))
        log.error("scan aborted stage=%s error=%s", e.stage, e)
        return summary
    except Exception as e:  # noqa: BLE001 - the loop must survive, and the count must show it
        metrics.inc("errors_total", {"stage": "scan"})
        summary["errors"].append("scan: %s: %s" % (type(e).__name__, e))
        log.error("scan crashed: %s", traceback.format_exc())
        return summary
    finally:
        # The runner-status gauges, AFTER the rerun path, so their two paged GETs never delay a rerun
        # decision, and whatever happened to it: an aborted rerun stage still observes the runners it
        # listed (the observation never raises). Only a failed runner list leaves nothing to observe.
        # runner_seen carries the pause starts that observe_runners stamped this scan.
        if sc.runners is not None:
            observe_runner_status(api, cfg, metrics, sc.runners, now, seen=state.runner_seen)
        # The scheduled runs need no runner list; they are read last, and never raise either. Their shown
        # run ids are saved on their own, after the scan's state save (persist_scheduled_shown).
        observe_scheduled_runs(api, cfg, metrics, now, store=store, state_data=state.data)
    summary["ok"] = True
    metrics.set("last_scan_timestamp_seconds", now)
    return summary


# --- http -----------------------------------------------------------------------------------
HEALTH = {"started": None, "last_ok": None}


class Handler(BaseHTTPRequestHandler):
    server_version = "ci-rerun-watchdog"

    def log_message(self, fmt, *a):
        pass

    def _send(self, code, body, ctype):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/")
        if path == "/healthz":
            last = METRICS.get("last_scan_timestamp_seconds")
            body = {"ok": True, "last_scan_age_seconds": (time.time() - last) if last else None}
            return self._send(200, json.dumps(body), "application/json")
        if path == "/metrics":
            return self._send(200, METRICS.render(), "text/plain; version=0.0.4; charset=utf-8")
        self._send(404, '{"error": "not found"}', "application/json")


def serve(port):
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    t = threading.Thread(target=srv.serve_forever, name="http", daemon=True)
    t.start()
    return srv


def main():
    logging.basicConfig(level=logging.INFO, format="[ci-rerun-watchdog] %(levelname)s %(message)s")
    cfg = Config.from_env()
    if not cfg.gitea_token:
        raise SystemExit("GITEA_TOKEN is empty")
    if not cfg.state_namespace:
        raise SystemExit("STATE_NAMESPACE is empty and the SA namespace file is unreadable")
    api = GiteaApi(UrllibTransport(cfg.gitea_url, cfg.gitea_token, cfg.http_timeout),
                   page_limit=cfg.page_limit, max_pages=cfg.max_pages)
    store = KubeState(cfg.state_namespace, cfg.state_configmap)
    HEALTH["started"] = time.time()
    init_metrics(METRICS, cfg)  # zeros are scrapeable before the first scan completes
    serve(cfg.port)
    log.info("starting dry_run=%s org=%s repos=%s interval=%ss lookback=%ss port=%s scheduled=%s",
             cfg.dry_run, cfg.gitea_org, ",".join(cfg.repos), cfg.scan_interval, cfg.lookback_seconds, cfg.port,
             ",".join("%s:%s" % pair for pair in cfg.scheduled_workflows) or "-")
    while True:
        t0 = time.time()
        summary = scan(api, store, cfg)
        log.info("scan ok=%s reruns=%d candidates=%s skipped=%s errors=%s took=%.1fs",
                 summary["ok"], len(summary["reruns"]), summary["candidates"],
                 summary["skipped"], summary["errors"], time.time() - t0)
        time.sleep(max(1.0, cfg.scan_interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
