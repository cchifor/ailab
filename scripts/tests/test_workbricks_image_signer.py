"""Unit tests of the Workbricks image signer (ADR 0051): kubernetes/apps/infrastructure/workbricks-release/signer.py
and the CronJob that runs it.

A fake forge serves one consistent reviewed main merge and its release.yml run; each test breaks exactly one fact and
expects a refusal naming it. The vault, cosign and publish_image.py's signing are faked at their call sites; the vault
request count they stand for was measured for real (signer.py, USES_PER_UNIT). The pinned code's load check runs a real
interpreter; against PIN's real files when WORKBRICKS_GIT names a Workbricks clone holding PIN's commit.
"""
import base64
import contextlib
import copy
import io
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import http.server
import unittest
import unittest.mock
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
RELEASE = ROOT / "kubernetes" / "apps" / "infrastructure" / "workbricks-release"
spec = importlib.util.spec_from_file_location("workbricks_image_signer", RELEASE / "signer.py")
signer = importlib.util.module_from_spec(spec)
sys.modules["workbricks_image_signer"] = signer
spec.loader.exec_module(signer)

SHA, HEAD, BASE, OLD = "a" * 40, "b" * 40, "c" * 40, "d" * 40


def setUpModule():
    """The budget starts when this module's tests do, not when a discovery run imported it."""
    signer.BUDGET = signer.Budget(signer.BUDGET_SECONDS)
RUN, JOB, PR = 9001, 77, 812
DIGESTS = {"sandbox": "sha256:" + "1" * 64, "sandbox-router": "sha256:" + "2" * 64}


def manifest(rev=SHA) -> str:
    return json.dumps({"build_revision": rev, "set": "base"}, sort_keys=True, separators=(",", ":"))


def log(lines=None) -> str:
    if lines is None:
        lines = []
        for unit in signer.UNITS:
            lines += [f"IMAGE registry.chifor.me/workbricks/{unit} {DIGESTS[unit]}",
                      f"MANIFEST registry.chifor.me/workbricks/{unit} {manifest()}"]
    return "\n".join(["2026-12-25T10:00:00.1000000Z building"] +
                     [f"2026-12-25T10:00:0{n}.1234567Z {l}" for n, l in enumerate(lines)]) + "\n"


def review(bot_id, commit=HEAD, state="APPROVED", rid=1, at="2026-12-25T09:00:00Z", **kw):
    return {"id": rid, "user": {"id": bot_id, "login": signer.BOTS.get(bot_id, "someone")}, "state": state,
            "commit_id": commit, "submitted_at": at, "dismissed": False, "stale": False, **kw}


READER = {"admin": False, "push": False, "pull": True}


def world():
    """One consistent reviewed merge: main = SHA (merge of PR head HEAD onto BASE)."""
    wb = "/repos/cchifor/workbricks"
    return {
        wb: {"full_name": "cchifor/workbricks", "permissions": dict(READER)},
        f"{wb}/branches/main": {"name": "main", "protected": True, "required_approvals": 2,
                                "enable_status_check": True, "status_check_contexts": ["CI / verify (pull_request)"],
                                "commit": {"id": SHA}},
        f"{wb}/actions/runs": {"workflow_runs": [
            {"id": RUN + 1, "path": "ci.yml@refs/heads/main", "event": "push", "head_sha": SHA, "head_branch": "main"},
            {"id": RUN, "path": signer.WORKFLOW_PATH, "event": "push", "head_sha": SHA, "head_branch": "main"}]},
        f"{wb}/actions/runs/{RUN}/jobs": {"jobs": [
            {"id": JOB, "name": "build", "status": "completed", "conclusion": "success", "head_sha": SHA},
            {"id": JOB + 1, "name": "publish", "status": "in_progress", "conclusion": "", "head_sha": SHA}]},
        f"{wb}/commits": [
            {"sha": SHA, "parents": [{"sha": BASE}, {"sha": HEAD}],
             "commit": {"message": f"Merge pull request 'feat: x' (#{PR}) from feat/x into main\n\nbody"}},
            {"sha": HEAD, "parents": [{"sha": BASE}], "commit": {"message": "feat: x"}},
            {"sha": BASE, "parents": [{"sha": OLD}], "commit": {"message": "Merge pull request 'y' (#1) from y into main"}},
            {"sha": OLD, "parents": [], "commit": {"message": "root"}}],
        f"{wb}/pulls/{PR}": {"merged": True, "merge_commit_sha": SHA, "base": {"ref": "main"}, "head": {"sha": HEAD},
                             "merged_by": {"id": 47}},
        f"{wb}/pulls/{PR}/reviews": [review(47, rid=10), review(48, rid=11)],
        f"{wb}/actions/jobs/{JOB}/logs": log(),
    }


class FakeForge(signer.Forge):
    def __init__(self, routes):
        self.routes, self.calls = routes, []
        super().__init__("http://forge.invalid", "t", opener=types.SimpleNamespace(open=None))

    def fetch(self, path):
        """The route's body; with the X-Total-Count header when the routes give one (`<path>#total`)."""
        self.calls.append(path)
        key = path.split("?")[0]
        if key not in self.routes:
            raise signer.Refused(f"GET {key} answered 404")
        value = self.routes[key]
        page = int(re.search(r"[?&]page=(\d+)", path)[1]) if re.search(r"[?&]page=\d", path) else 1
        if f"{key}?page={page}" in self.routes:      # a route that spells out a later page
            value = self.routes[f"{key}?page={page}"]
        elif page > 1 and isinstance(value, list):
            value = []
        elif page > 1 and isinstance(value, dict) and ({"jobs", "workflow_runs"} & value.keys()):
            value = {k: ([] if k in ("jobs", "workflow_runs") else v) for k, v in value.items()}
        headers = {"X-Total-Count": str(self.routes[f"{key}#total"])} if f"{key}#total" in self.routes else {}
        body = value if isinstance(value, bytes) else (value if isinstance(value, str) else json.dumps(value)).encode()
        return body, headers


def registry_ok(repo, digest):
    return digest


def candidates(forge):
    """[(run, its build job)] as main takes them: release.yml push runs whose single build succeeded."""
    return [(r, j) for r in signer.release_runs(forge) if (j := signer.build_job(forge, r)) is not None]


class Plan(unittest.TestCase):
    def plan(self, routes=None, registry=registry_ok):
        forge = FakeForge(routes or world())
        runs = candidates(forge)
        self.assertEqual(len(runs), 1)
        chain = signer.first_parents(forge, SHA)
        return signer.check_run(forge, runs[0][0], runs[0][1], chain, registry)

    def refused(self, routes, words, registry=registry_ok):
        with self.assertRaises(signer.Refused) as cm:
            self.plan(routes, registry)
        self.assertIn(words, str(cm.exception))

    def test_a_reviewed_merge_passes(self):
        p = self.plan()
        self.assertEqual((p["run"], p["commit"], p["pr"], p["prHead"], p["mergedBy"]), (RUN, SHA, PR, HEAD, "reviewer-claude"))
        self.assertEqual(p["approvals"], {"reviewer-claude": 10, "reviewer-codex": 11})
        self.assertEqual([(r, d) for r, d, _ in p["images"]],
                         [(f"registry.chifor.me/workbricks/{u}", DIGESTS[u]) for u in signer.UNITS])
        self.assertEqual(p["images"][0][2], manifest().encode())

    def test_a_run_of_another_event_is_refused(self):
        w = world()
        w["/repos/cchifor/workbricks/actions/runs"]["workflow_runs"][1]["head_branch"] = "feat/x"
        self.refused(w, "is not a push run")

    def test_only_release_yml_push_runs_with_a_successful_build_are_candidates(self):
        w = world()
        runs = w["/repos/cchifor/workbricks/actions/runs"]["workflow_runs"]
        runs.append(dict(runs[1], id=RUN - 1, path="release.yml@refs/heads/feat/x"))
        runs.append(dict(runs[1], id=RUN - 2, event="workflow_dispatch"))
        self.assertEqual([r["id"] for r in signer.release_runs(FakeForge(w))], [RUN])
        w["/repos/cchifor/workbricks/actions/runs/9001/jobs"]["jobs"][0]["status"] = "in_progress"
        self.assertEqual(candidates(FakeForge(w)), [])
        w = world()
        jobs = w["/repos/cchifor/workbricks/actions/runs/9001/jobs"]["jobs"]
        jobs.append(dict(jobs[0], id=JOB + 2))
        with self.assertRaises(signer.Refused) as cm:
            candidates(FakeForge(w))
        self.assertIn("has 2 jobs named build", str(cm.exception))

    def test_every_page_of_a_runs_jobs_is_read(self):
        """A second job named build on page 2 is found and refused; a listing short of its total_count, or one that
        never ends, is refused, never read in part."""
        jobs_path = "/repos/cchifor/workbricks/actions/runs/9001/jobs"
        w = world()
        page1 = w[jobs_path]
        page1["total_count"] = 3
        w[f"{jobs_path}?page=2"] = {"jobs": [dict(page1["jobs"][0], id=JOB + 9)], "total_count": 3}
        with self.assertRaises(signer.Refused) as cm:
            candidates(FakeForge(w))
        self.assertIn("has 2 jobs named build", str(cm.exception))
        w = world()
        w[jobs_path]["total_count"] = 3
        with self.assertRaises(signer.Refused) as cm:
            candidates(FakeForge(w))
        self.assertIn("listed 2 of its 3 jobs", str(cm.exception))
        w = world()
        w[jobs_path]["total_count"], w[f"{jobs_path}#total"] = 2, 3
        with self.assertRaises(signer.Refused) as cm:
            candidates(FakeForge(w))
        self.assertIn("gives two totals, 3 and 2", str(cm.exception))
        w = world()
        for page in range(2, signer.JOB_PAGES + 2):
            w[f"{jobs_path}?page={page}"] = {"jobs": [{"id": 1000 + page, "name": f"lint-{page}"}]}
        with self.assertRaises(signer.Refused) as cm:
            candidates(FakeForge(w))
        self.assertIn("lists more than", str(cm.exception))
        forge = FakeForge(world())
        self.assertEqual([j["id"] for _, j in candidates(forge)], [JOB])
        self.assertEqual([c for c in forge.calls if c.startswith(jobs_path)],
                         [f"{jobs_path}?limit=50&page=1", f"{jobs_path}?limit=50&page=2"])

    def test_every_page_of_a_prs_reviews_is_read(self):
        """A page shorter than PAGE_LIMIT is not the end (the forge may serve fewer per page): a bot's newer
        REQUEST_CHANGES on page 2 is found, read to an empty page or to the X-Total-Count. A listing short of its
        total, one that repeats a review, or one that never ends is refused."""
        path = f"/repos/cchifor/workbricks/pulls/{PR}/reviews"
        newer = review(48, state="REQUEST_CHANGES", rid=12, at="2026-12-25T10:00:00Z")
        for total in (None, 3):
            w = world()
            w[f"{path}?page=2"] = [newer]
            if total is not None:
                w[f"{path}#total"] = total
            self.refused(w, "reviewer-codex's last verdict is REQUEST_CHANGES")
        w = world()
        w[f"{path}#total"] = 3
        self.refused(w, f"PR #{PR} listed 2 of its 3 reviews")
        w = world()
        w[f"{path}?page=2"] = [review(47, rid=10)]
        self.refused(w, f"PR #{PR}'s reviews listing repeats id 10")
        w = world()
        for page in range(2, signer.REVIEW_PAGES + 2):
            w[f"{path}?page={page}"] = [review(99, rid=100 + page)]
        self.refused(w, f"PR #{PR} lists more than {signer.REVIEW_PAGES} pages of reviews")
        forge = FakeForge(dict(world(), **{f"{path}#total": 2}))   # the total reached: no further page is asked for
        runs = candidates(forge)
        signer.check_run(forge, runs[0][0], runs[0][1], signer.first_parents(forge, SHA), registry_ok)
        self.assertEqual([c for c in forge.calls if c.startswith(path)], [f"{path}?limit=50&page=1"])

    def test_a_short_page_of_runs_or_commits_is_not_the_end(self):
        """main's runs: the release run on page 2, after a short page 1, is a candidate; the window ends at RUN_PAGES
        with what was read (an older run is no candidate), never refused. The commits walk goes on past a short page."""
        runs_path = "/repos/cchifor/workbricks/actions/runs"
        w = world()
        ci, release = w[runs_path]["workflow_runs"]
        w[runs_path] = {"workflow_runs": [ci]}
        w[f"{runs_path}?page=2"] = {"workflow_runs": [release]}
        self.assertEqual([r["id"] for r, _ in candidates(FakeForge(w))], [RUN])
        w[runs_path] = {"workflow_runs": [ci, release]}
        w[f"{runs_path}?page=2"] = {"workflow_runs": [dict(release)]}   # a new run pushed the release run onto page 2
        self.assertEqual([r["id"] for r in signer.release_runs(FakeForge(w))], [RUN])
        w = world()
        for page in range(1, signer.RUN_PAGES + 2):
            w[runs_path if page == 1 else f"{runs_path}?page={page}"] = {"workflow_runs": [dict(ci, id=page)]}
        forge = FakeForge(w)
        self.assertEqual(signer.release_runs(forge), [])
        self.assertEqual(len([c for c in forge.calls if c.startswith(runs_path)]), signer.RUN_PAGES)
        commits_path = "/repos/cchifor/workbricks/commits"
        w = world()
        w[f"{commits_path}?page=2"] = w[commits_path][2:]
        w[commits_path] = w[commits_path][:2]
        self.assertEqual(list(signer.first_parents(FakeForge(w), SHA)), [SHA, BASE, OLD])

    def test_the_build_job_at_another_commit_is_refused(self):
        w = world()
        w["/repos/cchifor/workbricks/actions/runs/9001/jobs"]["jobs"][0]["head_sha"] = HEAD
        self.refused(w, "ran at another commit")

    def test_a_commit_off_the_first_parent_chain_is_refused(self):
        w = world()
        w["/repos/cchifor/workbricks/actions/runs"]["workflow_runs"][1]["head_sha"] = HEAD
        w["/repos/cchifor/workbricks/actions/runs/9001/jobs"]["jobs"][0]["head_sha"] = HEAD
        self.refused(w, "not on main's first-parent chain")

    def test_a_non_merge_commit_is_refused(self):
        w = world()
        w["/repos/cchifor/workbricks/commits"][0]["parents"] = [{"sha": BASE}]
        self.refused(w, "is not a merge commit")

    def test_a_merge_that_is_no_pr_merge_is_refused(self):
        w = world()
        w["/repos/cchifor/workbricks/commits"][0]["commit"]["message"] = "Merge branch 'main' into feat/x"
        self.refused(w, "is not a PR merge into main")

    def test_a_pr_whose_head_is_not_the_second_parent_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/pulls/{PR}"]["head"]["sha"] = OLD
        self.refused(w, "is not the merge commit's second parent")

    def test_a_pr_merged_as_another_commit_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/pulls/{PR}"]["merge_commit_sha"] = OLD
        self.refused(w, "did not merge as")

    def test_a_merge_by_someone_else_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/pulls/{PR}"]["merged_by"]["id"] = 99
        self.refused(w, "not merged by a review bot or the owner")

    def test_an_approval_of_an_older_head_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/pulls/{PR}/reviews"][1]["commit_id"] = OLD
        self.refused(w, "reviewer-codex approved")

    def test_a_last_verdict_of_request_changes_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/pulls/{PR}/reviews"].append(
            review(48, state="REQUEST_CHANGES", rid=12, at="2026-12-25T09:30:00Z"))
        self.refused(w, "reviewer-codex's last verdict is REQUEST_CHANGES")

    def test_an_approval_by_a_lookalike_account_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/pulls/{PR}/reviews"][1]["user"] = {"id": 4848, "login": "reviewer-codex"}
        self.refused(w, "reviewer-codex (id 48) never gave a verdict")

    def test_a_stale_approval_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/pulls/{PR}/reviews"][0]["stale"] = True
        self.refused(w, "dismissed or stale")

    def test_a_second_image_line_for_a_unit_is_refused(self):
        w = world()
        extra = f"IMAGE registry.chifor.me/workbricks/sandbox {'sha256:' + '3' * 64}"
        w[f"/repos/cchifor/workbricks/actions/jobs/{JOB}/logs"] = log() + extra + "\n"
        self.refused(w, "not one pair per unit")

    def test_a_missing_manifest_line_is_refused(self):
        w = world()
        lines = [l.split("Z ", 1)[1] for l in log().splitlines()[1:]]
        w[f"/repos/cchifor/workbricks/actions/jobs/{JOB}/logs"] = log([l for l in lines if "sandbox-router {" not in l])
        self.refused(w, "not one pair per unit")

    def test_lines_out_of_order_are_refused(self):
        w = world()
        lines = [l.split("Z ", 1)[1] for l in log().splitlines()[1:]]
        w[f"/repos/cchifor/workbricks/actions/jobs/{JOB}/logs"] = log(lines[2:] + lines[:2])
        self.refused(w, "not one pair per unit")

    def test_an_image_of_another_repository_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/actions/jobs/{JOB}/logs"] = log().replace("workbricks/sandbox-router", "workbricks/other")
        self.refused(w, "not one pair per unit")

    def test_a_malformed_digest_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/actions/jobs/{JOB}/logs"] = log().replace(DIGESTS["sandbox"], "sha256:abc")
        self.refused(w, "digest is not sha256:<64 hex>")

    def test_a_manifest_of_another_revision_is_refused(self):
        w = world()
        w[f"/repos/cchifor/workbricks/actions/jobs/{JOB}/logs"] = log().replace(manifest(), manifest(HEAD), 1)
        self.refused(w, "names revision")

    def test_a_digest_the_registry_does_not_serve_is_refused(self):
        self.refused(world(), "the registry answered digest", registry=lambda repo, digest: "sha256:" + "9" * 64)


class Protection(unittest.TestCase):
    def branch(self, **kw):
        return {**world()["/repos/cchifor/workbricks/branches/main"], **kw}

    def test_the_pinned_form_passes_and_a_stronger_one_too(self):
        signer.check_protection(self.branch())
        signer.check_protection(self.branch(required_approvals=3, status_check_contexts=["CI / verify (pull_request)", "x"]))

    def test_each_weakening_is_refused(self):
        for kw, words in (({"protected": False}, "not a protected branch"),
                          ({"required_approvals": 1}, "fewer than 2"),
                          ({"enable_status_check": False}, "status check is off"),
                          ({"status_check_contexts": []}, "no longer requires the status checks")):
            with self.subTest(kw=kw), self.assertRaises(signer.Refused) as cm:
                signer.check_protection(self.branch(**kw))
            self.assertIn(words, str(cm.exception))

    def test_the_forge_credential_must_be_a_read_only_reader(self):
        """Read from the repository's own answer (scope read:repository), never GET /user (read:user)."""
        FakeForge(world())
        for perms in ({**READER, "push": True}, {**READER, "admin": True}, {**READER, "pull": False}, {}, None):
            routes = world()
            routes["/repos/cchifor/workbricks"]["permissions"] = perms
            with self.subTest(perms=perms), self.assertRaises(signer.Refused) as cm:
                FakeForge(routes)
            self.assertIn("is not a read-only reader of cchifor/workbricks", str(cm.exception))
        self.assertNotIn("/user", FakeForge(world()).calls)


def envelope(predicate, digest=DIGESTS["sandbox"], kind=signer.PREDICATE_TYPE) -> str:
    """One line of cosign verify-attestation's output: a DSSE envelope around an in-toto statement."""
    statement = {"_type": "https://in-toto.io/Statement/v0.1", "predicateType": kind,
                 "subject": [{"name": "registry.chifor.me/workbricks/sandbox", "digest": {"sha256": digest[7:]}}],
                 "predicate": json.loads(predicate) if isinstance(predicate, str) else predicate}
    return json.dumps({"payloadType": "application/vnd.in-toto+json",
                       "payload": base64.b64encode(json.dumps(statement).encode()).decode(), "signatures": [{"sig": "x"}]})


class Signed(unittest.TestCase):
    REF = f"registry.chifor.me/workbricks/sandbox@{DIGESTS['sandbox']}"

    def run_fake(self, verify_rc=0, commit=SHA, kind=signer.LEGACY_SIGNATURE_TYPE, attest_rc=0, attestations=None):
        lines = [envelope(manifest())] if attestations is None else attestations

        def run(argv, **kw):
            if argv[1] == "verify":
                out = [{"critical": {"type": kind, "image": {"docker-manifest-digest": DIGESTS["sandbox"]}},
                        "optional": {"commit": commit}}]
                return types.SimpleNamespace(returncode=verify_rc, stdout=json.dumps(out).encode())
            return types.SimpleNamespace(returncode=attest_rc, stdout="\n".join(lines).encode())
        return run

    def is_signed(self, **kw):
        return signer.signed("/tools/cosign", self.REF, SHA, manifest().encode(), ["k1", "k2"], run=self.run_fake(**kw))

    def test_a_verifying_signature_and_attestation_for_the_commit_count(self):
        self.assertTrue(self.is_signed())
        self.assertTrue(self.is_signed(attestations=[envelope(manifest(OLD)), "not json", envelope(manifest())]))

    def test_anything_less_is_unsigned(self):
        for kw in ({"verify_rc": 1}, {"commit": HEAD}, {"kind": "https://sigstore.dev/cosign/sign/v1"}, {"attest_rc": 1}):
            with self.subTest(kw=kw):
                self.assertFalse(self.is_signed(**kw))

    def test_cosign_runs_offline_with_only_its_own_environment(self):
        """Each verify names a key and skips the transparency log, and runs with PATH, HOME and the empty TUF_ROOT
        alone: a SIGSTORE_* or TUF_* override in the pod's environment never reaches cosign (the egress check,
        scripts/tests/test-workbricks-signer-offline.sh, measured these flags make no outbound request)."""
        calls, fake = [], self.run_fake()

        def run(argv, **kw):
            calls.append((argv, kw.get("env")))
            return fake(argv, **kw)
        overrides = {"TUF_MIRROR": "https://tuf.invalid", "SIGSTORE_REKOR_PUBLIC_KEY": "/x", "HOME": "/work"}
        with unittest.mock.patch.dict(os.environ, overrides):
            self.assertTrue(signer.signed("/tools/cosign", self.REF, SHA, manifest().encode(), ["k1"], run=run))
        self.assertEqual([argv[1] for argv, _ in calls], ["verify", "verify-attestation"])
        for argv, env in calls:
            self.assertEqual(argv[2:5], ["--key", "k1", "--insecure-ignore-tlog"])
            self.assertEqual(env, {"PATH": "/usr/bin:/bin", "HOME": "/work", "TUF_ROOT": "/work/tuf-empty"})

    def test_an_interrupted_signing_is_attested_again(self):
        """The digest was signed for SHA but signing stopped before the attestation; an attestation of the same digest
        from another commit's build (OLD) verifies. That is not this run's attestation: the digest stays unsigned."""
        self.assertFalse(self.is_signed(attestations=[envelope(manifest(OLD))]))
        self.assertFalse(self.is_signed(attestations=[]))

    def test_an_attestation_must_be_of_this_manifest_and_digest_alone(self):
        other_set = json.dumps({"build_revision": SHA, "set": "kind-test"})
        for lines in ([envelope(other_set)], [envelope(manifest(), digest=DIGESTS["sandbox-router"])],
                      [envelope(manifest(), kind="https://slsa.dev/provenance/v1")], [envelope("[1]")],
                      [json.dumps({"payload": "%%%"})]):
            with self.subTest(lines=lines):
                self.assertFalse(self.is_signed(attestations=lines))


class PinnedCode(unittest.TestCase):
    def test_files_whose_hash_is_not_pinned_are_refused(self):
        routes = world()
        for rel in signer.PIN["files"]:
            routes[f"/repos/cchifor/workbricks/raw/{rel}"] = b"print('other code')\n"
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(signer.Refused) as cm:
            signer.fetch_pinned(FakeForge(routes), Path(tmp))
        self.assertIn("not the pinned", str(cm.exception))

    def test_pinned_files_land_at_their_paths_from_the_pinned_commit(self):
        routes, bodies = world(), {}
        for rel in signer.PIN["files"]:
            bodies[rel] = f"# {rel}\n".encode()
            routes[f"/repos/cchifor/workbricks/raw/{rel}"] = bodies[rel]
        pin = {"commit": signer.PIN["commit"], "files": {r: hashlib.sha256(b).hexdigest() for r, b in bodies.items()}}
        old, signer.PIN = signer.PIN, pin
        try:
            forge = FakeForge(routes)
            with tempfile.TemporaryDirectory() as tmp:
                script = signer.fetch_pinned(forge, Path(tmp))
                self.assertEqual(script, Path(tmp) / "scripts" / "publish_image.py")
                for rel, body in bodies.items():
                    self.assertEqual((Path(tmp) / rel).read_bytes(), body)
        finally:
            signer.PIN = old
        self.assertTrue(all(f"ref={pin['commit']}" in c for c in forge.calls if "/raw/" in c))

    def test_the_pin_names_a_commit_and_publish_image_py_alone(self):
        """Since workbricks#754, `sign` imports no repository module: publish_image.py is the only file fetched."""
        self.assertRegex(signer.PIN["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(set(signer.PIN["files"]), {"scripts/publish_image.py"})
        for h in signer.PIN["files"].values():
            self.assertRegex(h, r"^[0-9a-f]{64}$")


def tree(root: Path, files: dict) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root / "scripts" / "publish_image.py"


USAGE = "import sys\nif __name__ == '__main__':\n    print('usage: publish_image.py ...', file=sys.stderr)\n    sys.exit(2)\n"


class PinnedCodeLoads(unittest.TestCase):
    """The load check and the signing step run the fetched publish_image.py isolated (pinned_argv), with a real
    interpreter."""

    def check(self, files: dict, cwd=None) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            script = tree(Path(tmp) / "w", files)
            old = os.getcwd()
            os.chdir(cwd or tmp)
            try:
                signer.check_loads(script, {"PATH": "/usr/bin:/bin", "HOME": tmp})
                return "loads"
            except signer.Refused as e:
                return str(e)
            finally:
                os.chdir(old)

    def test_a_module_beside_the_script_stays_out(self):
        """`python3 -I script` leaves the script's directory off sys.path (3.11+): a module planted beside the fetched
        publish_image.py is never imported in its place (the shadowing path workbricks#754's isolation check closes)."""
        got = self.check({"scripts/publish_image.py": "import sibling\n" + USAGE, "scripts/sibling.py": "X = 1\n"})
        self.assertIn("No module named 'sibling'", got)

    def test_the_script_runs_isolated(self):
        """#754's `sign` refuses unless sys.flags.isolated: the load check's command line gives it."""
        self.assertEqual(self.check({"scripts/publish_image.py":
                                     "import sys\nassert sys.flags.isolated and sys.flags.safe_path\n" + USAGE}),
                         "loads")

    def test_a_tree_that_misses_a_module_does_not_load(self):
        got = self.check({"scripts/publish_image.py": "import missing_module\n" + USAGE})
        self.assertIn("does not load (exit 1)", got)
        self.assertIn("ModuleNotFoundError: No module named 'missing_module'", got)

    def test_the_working_directory_stays_out(self):
        with tempfile.TemporaryDirectory() as cwd:
            (Path(cwd) / "planted.py").write_text("X = 1\n")
            got = self.check({"scripts/publish_image.py": "import planted\n" + USAGE}, cwd=cwd)
        self.assertIn("No module named 'planted'", got)

    def test_a_script_that_does_not_print_its_usage_does_not_load(self):
        self.assertIn("does not load (exit 0)", self.check({"scripts/publish_image.py": "print('hi')\n"}))

    def test_pins_real_files_load_under_the_signers_command_line(self):
        """PIN's real files, fetched through fetch_pinned (hash checks included) from a FakeForge fed by a Workbricks
        clone (WORKBRICKS_GIT), pass the load check, and `sign` without its arguments reaches its own usage (exit 2)."""
        clone = os.environ.get("WORKBRICKS_GIT")
        have = clone and subprocess.run(["git", "-C", clone, "cat-file", "-e", signer.PIN["commit"]],
                                        capture_output=True).returncode == 0
        if not have:
            self.skipTest("WORKBRICKS_GIT does not name a Workbricks clone holding PIN's commit")
        routes = world()
        for rel in signer.PIN["files"]:
            routes[f"/repos/cchifor/workbricks/raw/{rel}"] = subprocess.run(
                ["git", "-C", clone, "show", f"{signer.PIN['commit']}:{rel}"], capture_output=True, check=True).stdout
        with tempfile.TemporaryDirectory() as tmp:
            script = signer.fetch_pinned(FakeForge(routes), Path(tmp) / "workbricks")
            env = {"PATH": "/usr/bin:/bin", "HOME": tmp}
            signer.check_loads(script, env)
            p = subprocess.run(signer.pinned_argv(script, "sign"), env=env, capture_output=True, cwd=tmp, timeout=60)
            self.assertEqual(p.returncode, 2, p.stderr.decode())
            self.assertIn("usage: scripts/publish_image.py sign", p.stderr.decode())


class FakeVault(signer.Vault):
    def __init__(self, uses=13, keys=None):
        self.addr, self.token, self.calls, self.uses = "https://vault.invalid", "", [], uses
        self.keys = keys

    def call(self, method, path, body=None, timeout=None):
        self.calls.append((method, path))
        if path == "auth/kubernetes/login":
            self.assertion = body
            return {"auth": {"client_token": "s.tok", "num_uses": self.uses}}
        if path.startswith("transit/keys/"):
            der = self.keys[path.rsplit("/", 1)[1]]
            pem = "-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(der).decode() + "\n-----END PUBLIC KEY-----\n"
            return {"data": {"keys": {"1": {"public_key": pem}}}}
        if path == "auth/token/revoke-self":
            if self.revoke_error:
                raise self.revoke_error
            return {}
        raise AssertionError(path)

    revoke_error = None


class Signing(unittest.TestCase):
    PINNED = {k: signer.pem_der((RELEASE / "keys" / f).read_text()) for k, f in signer.KEY_FILES.items()}
    PLAN = {"run": RUN, "commit": SHA}
    UNSIGNED = [(f"registry.chifor.me/workbricks/{u}", DIGESTS[u], manifest().encode()) for u in signer.UNITS]

    def go(self, vault, rc=0):
        calls = []

        def run(argv, env, **kw):
            calls.append((argv, env))
            return types.SimpleNamespace(returncode=rc, stdout=(argv[4] + "\n").encode() if rc == 0 else b"", stderr=b"")
        with tempfile.TemporaryDirectory() as tmp:
            try:
                return signer.sign_plan(self.PLAN, self.UNSIGNED, vault, "jwt", self.PINNED, Path("/w/publish_image.py"),
                                        {"HOME": tmp, "PATH": "/tools"}, run=run), calls
            except signer.Refused as e:
                return e, calls

    def test_each_unit_is_signed_with_the_pinned_code_and_the_token_is_revoked(self):
        vault = FakeVault(keys=self.PINNED)
        out, calls = self.go(vault)
        self.assertEqual(out, [f"{r}@{d}" for r, d, _ in self.UNSIGNED])
        self.assertEqual(vault.assertion, {"role": "workbricks-c1-image-signer", "jwt": "jwt"})
        for (argv, env), (repo, digest, _) in zip(calls, self.UNSIGNED):
            self.assertEqual(argv[1:5], ["-I", "/w/publish_image.py", "sign", f"{repo}@{digest}"])
            self.assertEqual(argv[6:], [SHA, f"run={RUN}", "ref=refs/heads/main"])
            self.assertEqual((env["VAULT_TOKEN"], env["PUBLISH_TRANSIT_KEY"]), ("s.tok", "workbricks-c1-image"))
            # P1's `sign` exits 2 without PUBLISH_REGISTRY and refuses a repository not directly under it.
            self.assertEqual(env["PUBLISH_REGISTRY"], "registry.chifor.me/workbricks")
            self.assertEqual(repo.rpartition("/")[0], env["PUBLISH_REGISTRY"])
        self.assertEqual(vault.calls[-1], ("POST", "auth/token/revoke-self"))
        self.assertEqual(vault.token, "")

    def test_a_short_use_cap_is_refused_before_anything_is_signed(self):
        vault = FakeVault(uses=12, keys=self.PINNED)
        out, calls = self.go(vault)
        self.assertIsInstance(out, signer.Refused)
        self.assertIn("this run needs 13", str(out))
        self.assertEqual(calls, [])
        self.assertEqual(vault.calls[-1], ("POST", "auth/token/revoke-self"))

    def test_a_use_cap_above_one_run_of_every_unit_is_refused(self):
        """The role allows exactly uses_needed(len(UNITS)): a token allowing more is a widened role, refused before
        anything is signed, whatever this run needs. The exact cap passes for a run of fewer units."""
        vault = FakeVault(uses=signer.uses_needed(len(signer.UNITS)) + 1, keys=self.PINNED)
        out, calls = self.go(vault)
        self.assertIsInstance(out, signer.Refused)
        self.assertIn("allows 14 uses, more than one run of every unit needs (13)", str(out))
        self.assertEqual(calls, [])
        self.assertEqual(vault.calls[-1], ("POST", "auth/token/revoke-self"))
        vault = FakeVault(uses=13, keys=self.PINNED)
        with unittest.mock.patch.object(self, "UNSIGNED", self.UNSIGNED[:1]):
            out, calls = self.go(vault)
        self.assertEqual((out, len(calls)), ([f"{self.UNSIGNED[0][0]}@{self.UNSIGNED[0][1]}"], 1))

    def test_a_vault_key_that_is_not_the_pinned_one_is_refused(self):
        keys = dict(self.PINNED, **{"workbricks-c1-image-standby": self.PINNED["workbricks-c1-image"]})
        vault = FakeVault(keys=keys)
        out, calls = self.go(vault)
        self.assertIsInstance(out, signer.Refused)
        self.assertIn("workbricks-c1-image-standby is not the key admission pins", str(out))
        self.assertEqual(calls, [])
        self.assertEqual(vault.calls[-1], ("POST", "auth/token/revoke-self"))

    def test_a_failed_signing_step_is_refused_and_the_token_revoked(self):
        vault = FakeVault(keys=self.PINNED)
        out, calls = self.go(vault, rc=1)
        self.assertIsInstance(out, signer.Refused)
        self.assertEqual(len(calls), 1)
        self.assertEqual(vault.calls[-1], ("POST", "auth/token/revoke-self"))

    def test_a_failed_revoke_never_replaces_the_outcome(self):
        vault = FakeVault(keys=self.PINNED)
        vault.revoke_error = signer.Refused("vault POST auth/token/revoke-self answered 403")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            out, calls = self.go(vault)
        self.assertEqual(out, [f"{r}@{d}" for r, d, _ in self.UNSIGNED], "the images are signed: the run says so")
        self.assertEqual(vault.token, "")
        self.assertIn("revoking the vault token failed: Refused: vault POST auth/token/revoke-self answered 403",
                      err.getvalue())
        vault = FakeVault(keys=self.PINNED)
        vault.revoke_error = OSError("network unreachable")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            out, _ = self.go(vault, rc=1)
        self.assertIsInstance(out, signer.Refused)
        self.assertIn("publish_image.py sign", str(out), "the signing failure is reported, not the revoke's")
        self.assertIn("revoking the vault token failed: OSError: network unreachable", err.getvalue())

    def test_the_docker_config_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = signer.docker_config(Path(tmp) / "docker", "pw")
            cfg = d / "config.json"
            self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)
            auth = json.loads(cfg.read_text())["auths"]["registry.chifor.me"]["auth"]
            self.assertEqual(base64.b64decode(auth), b"workbricks-ci:pw")


class Sizing(unittest.TestCase):
    def test_the_role_allows_exactly_one_run_of_both_units(self):
        text = (ROOT / "kubernetes/apps/infrastructure/security/openbao/workbricks-c1-provision-job.yaml").read_text()
        m = re.search(r"write_role workbricks-c1-image-signer workbricks-image-signer workbricks-release \"\$IMAGE_POLICY\" \\\n"
                      r"\s+\"\$IMAGE_SIGNER_AUDIENCE\" 600 600 (\d+) true", text)
        self.assertIsNotNone(m)
        self.assertEqual(int(m.group(1)), signer.uses_needed(len(signer.UNITS)))
        self.assertEqual(signer.uses_needed(2), 13)


def rendered():
    docs = {}
    for name in ("signer-cronjob.yaml", "signer-network-policy.yaml", "credentials/secrets.yaml", "kustomization.yaml",
                 "credentials/kustomization.yaml"):
        docs[name] = [d for d in yaml.safe_load_all((RELEASE / name).read_text()) if d]
    return docs


def unit_files(directory: Path) -> set[Path]:
    """The local files a kustomization directory renders: its resources, through every directory it lists."""
    kz = yaml.safe_load((directory / "kustomization.yaml").read_text())
    out = set()
    for r in kz.get("resources") or []:
        target = (directory / r).resolve()
        out |= unit_files(target) if target.is_dir() else {target}
    return out


def flux_unit(name: str) -> dict:
    (ks,) = [d for d in yaml.safe_load_all((ROOT / "kubernetes/apps/clusters/ai" / f"{name}.yaml").read_text()) if d]
    return ks


class OfflineScript(unittest.TestCase):
    def test_the_network_is_a_pinned_10_251_subnet_by_default(self):
        """Never docker's default pool (a used-up host gets 192.168.x.0/20, which overlaps the LAN): 10.251.151.0/24
        unless WB_OFFLINE_SUBNET names another, and the script's one network is created on it."""
        text = (ROOT / "scripts/tests/test-workbricks-signer-offline.sh").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^SUBNET=.*$", text, re.M), ["SUBNET=${WB_OFFLINE_SUBNET:-10.251.151.0/24}"])
        self.assertEqual(re.findall(r"docker network create[^|]*", text), ['docker network create --subnet "$SUBNET" $NET >/dev/null '])
        self.assertEqual(text.count("10.251.151"), 1, "no other line names an address on the default subnet")
        self.assertIn('[[ $SUBNET =~ ^10\\.251\\.([0-9]{1,3})\\.0/24$ ]] && (( BASH_REMATCH[1] <= 255 )) ||\n'
                      '  { echo "FAIL: WB_OFFLINE_SUBNET must be a 10.251.x.0/24, not $SUBNET"; exit 2; }', text)
        # Every container and the network carry the octet: a run on another subnet leaves a .151 run alone.
        self.assertEqual(re.findall(r"--name (\S+)", text), ["$LAB", "$ZOTC", "$BAOC", "$FW"])
        self.assertIn("LAB=wb-offline-lab-$X NET=wb-offline-net-$X FW=wb-offline-fw-$X BAOC=wb-offline-bao-$X "
                      "ZOTC=wb-offline-zot-$X\n", text)

    def test_it_signs_as_754s_sign_needs_and_counts_the_vault_uses(self):
        """The offline check (runbook condition 6) feeds Workbricks #754's `sign` what a release gives it (a labelled
        image, its canonical manifest, PUBLISH_REGISTRY), through a token of the role's own policy, and fails unless
        one unit's sign spends signer.py's USES_PER_UNIT and the label, canonical-form and registry refusals spend
        none."""
        text = (ROOT / "scripts/tests/test-workbricks-signer-offline.sh").read_text(encoding="utf-8")
        self.assertIn("open('$D/uses', 'w').write(str(m.USES_PER_UNIT))", text)
        self.assertIn('if [ "$SIGN_USES" = "$(cat "$D/uses")" ]; then', text)
        self.assertIn("workbricks-c1-provision-job.yaml", text)
        self.assertIn('-policy=workbricks-c1-image-signer -no-default-policy', text)
        self.assertIn('-e PUBLISH_REGISTRY="${REGISTRY_FOR_SIGN:-127.0.0.1:5000/workbricks}"', text)
        self.assertIn('"config": {"Labels": {"org.workbricks.build-manifest": label}}', text)
        self.assertEqual(len(re.findall(r"^\s*(?:\S+=\S+ \\\n\s*)?step refusal ", text, re.M)), 3)
        self.assertIn('[ "${c[0]}${c[2]}${c[3]}$v6$USED" = 00000 ]', text)


class Manifests(unittest.TestCase):
    docs = rendered()
    cron = docs["signer-cronjob.yaml"][0]
    pod = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]

    def test_the_cronjob_runs_unsuspended_one_job_at_a_time(self):
        """The unsuspend PR set suspend: false (runbook, conditions 1-10); a missing field would also run it."""
        s = self.cron["spec"]
        self.assertIs(s["suspend"], False)
        self.assertEqual((s["concurrencyPolicy"], s["jobTemplate"]["spec"]["backoffLimit"]), ("Forbid", 0))
        self.assertLess(s["jobTemplate"]["spec"]["activeDeadlineSeconds"], 600)

    def test_the_scripts_budget_fits_inside_the_jobs_deadline(self):
        """The deadline kills without a `finally`: the script stops first, with a minute left for the pod's start."""
        deadline = self.cron["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"]
        self.assertLessEqual(signer.BUDGET_SECONDS + 60, deadline)
        need = signer.LOAD_TIMEOUT + signer.SIGN_TIMEOUT * len(signer.UNITS) + signer.REVOKE_RESERVE
        self.assertLessEqual(need, signer.BUDGET_SECONDS, "a run can still be signed within the budget")
        self.assertLess(signer.REVOKE_TIMEOUT, signer.REVOKE_RESERVE)

    def test_the_pod_is_the_signer_with_only_its_projected_token(self):
        self.assertEqual(self.pod["serviceAccountName"], "workbricks-image-signer")
        self.assertIs(self.pod["automountServiceAccountToken"], False)
        tokens = [s["serviceAccountToken"] for v in self.pod["volumes"] if "projected" in v
                  for s in v["projected"]["sources"] if "serviceAccountToken" in s]
        self.assertEqual(tokens, [{"audience": "openbao-workbricks-image-signer", "expirationSeconds": 600, "path": "token"}])

    def test_images_are_pinned_by_digest_through_the_registry_mirror(self):
        for c in self.pod["initContainers"] + self.pod["containers"]:
            self.assertRegex(c["image"], r"^registry\.chifor\.me/[a-z0-9/._-]+(:[\w.-]+)?@sha256:[0-9a-f]{64}$")
        self.assertIn("sigstore/cosign/cosign:v3.1.3-dev@", self.pod["initContainers"][0]["image"])

    def test_every_container_meets_restricted(self):
        self.assertIs(self.pod["securityContext"]["runAsNonRoot"], True)
        self.assertEqual(self.pod["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        for c in self.pod["initContainers"] + self.pod["containers"]:
            sc = c["securityContext"]
            self.assertEqual((sc["allowPrivilegeEscalation"], sc["readOnlyRootFilesystem"], sc["capabilities"]),
                             (False, True, {"drop": ["ALL"]}))

    def test_the_network_policy_selects_the_signer_pod(self):
        np = self.docs["signer-network-policy.yaml"][0]
        labels = self.cron["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]
        self.assertTrue(np["spec"]["podSelector"]["matchLabels"].items() <= labels.items())
        self.assertEqual(np["spec"]["policyTypes"], ["Ingress", "Egress"])
        self.assertNotIn("ingress", np["spec"])

    def test_the_network_policy_reaches_exactly_dns_openbao_the_forge_and_the_registry(self):
        """The signer's whole reach, pinned: a widened destination, port or peer fails here, not in review."""
        np = self.docs["signer-network-policy.yaml"][0]

        def peer(ns, **labels):
            return {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": ns}},
                    "podSelector": {"matchLabels": labels}}
        self.assertEqual(np["spec"]["egress"], [
            {"to": [peer("kube-system", **{"k8s-app": "kube-dns"})],
             "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}]},
            {"to": [peer("openbao", **{"app.kubernetes.io/name": "openbao", "component": "server"})],
             "ports": [{"port": 8200, "protocol": "TCP"}]},
            {"to": [peer("gitea", **{"app.kubernetes.io/name": "gitea", "app.kubernetes.io/instance": "gitea"})],
             "ports": [{"port": 3443, "protocol": "TCP"}]},
            # the registry LXC on Home and, for C2's move, on the Infra VLAN (same host number)
            {"to": [{"ipBlock": {"cidr": "192.168.0.36/32"}}, {"ipBlock": {"cidr": "192.168.2.36/32"}}],
             "ports": [{"port": 443, "protocol": "TCP"}]},
        ])
        # The pod's endpoints are those destinations.
        env = {e["name"]: e["value"] for e in self.pod["containers"][0]["env"]}
        self.assertEqual((env["FORGE_URL"], env["VAULT_ADDR"]),
                         ("https://gitea-tls.gitea.svc.cluster.local:3443", "https://openbao.openbao.svc:8200"))
        self.assertEqual(env["FORGE_CACERT"], env["VAULT_CACERT"], "the forge is verified against the ailab CA")

    def test_the_forge_is_the_tls_listener_the_ailab_ca_certified(self):
        """Condition 8: FORGE_URL is the forge's in-pod TLS listener (apps/gitea/internal-tls.yaml, ailab#3025): its
        certificate names FORGE_URL's host alone and comes from ClusterIssuer ailab-ca, the issuer of the certificate
        whose ca.crt FORGE_CACERT reads, so the signer trusts exactly the CA that certified the listener. The Service
        answers on FORGE_URL's port and selects the pods the egress rule reaches."""
        gitea = [d for d in yaml.safe_load_all((ROOT / "kubernetes" / "apps" / "apps" / "gitea" / "internal-tls.yaml")
                                               .read_text(encoding="utf-8")) if d]
        cert = [d for d in gitea if d["kind"] == "Certificate"][0]
        svc = [d for d in gitea if d["kind"] == "Service"][0]
        c = self.pod["containers"][0]
        env = {e["name"]: e["value"] for e in c["env"]}
        url = signer.urllib.parse.urlsplit(env["FORGE_URL"])
        self.assertEqual((url.scheme, url.path), ("https", ""))
        self.assertEqual(cert["spec"]["dnsNames"], [url.hostname])
        self.assertEqual(url.hostname, f"{svc['metadata']['name']}.{svc['metadata']['namespace']}.svc.cluster.local")
        self.assertEqual([p["port"] for p in svc["spec"]["ports"]], [url.port])
        ailab_ca = {"name": "ailab-ca", "kind": "ClusterIssuer", "group": "cert-manager.io"}
        self.assertEqual(cert["spec"]["issuerRef"], ailab_ca)
        # FORGE_CACERT is ca.crt of the Secret mounted at its directory, which a credentials-unit Certificate from the
        # same issuer makes (cert-manager writes the issuing CA there: for ailab-ca, the ailab root).
        mounts = {m["mountPath"]: m["name"] for m in c["volumeMounts"]}
        ca_dir, _, ca_file = env["FORGE_CACERT"].rpartition("/")
        volume = [v for v in self.pod["volumes"] if v["name"] == mounts[ca_dir]][0]["secret"]
        self.assertEqual({i["path"]: i["key"] for i in volume["items"]}, {ca_file: "ca.crt"})
        (issuing,) = [d for d in self.docs["credentials/secrets.yaml"]
                      if d["kind"] == "Certificate" and d["spec"]["secretName"] == volume["secretName"]]
        self.assertEqual(issuing["spec"]["issuerRef"], ailab_ca)
        # The egress reaches the listener's pods on its port alone; never the plain http port.
        np = self.docs["signer-network-policy.yaml"][0]
        gitea_ns = {"kubernetes.io/metadata.name": "gitea"}
        (forge,) = [r for r in np["spec"]["egress"] if r["to"][0].get("namespaceSelector", {}).get("matchLabels") == gitea_ns]
        self.assertEqual(forge["to"][0]["podSelector"]["matchLabels"], svc["spec"]["selector"])
        self.assertEqual(forge["ports"], [{"port": svc["spec"]["ports"][0]["targetPort"], "protocol": "TCP"}])

    def test_the_cronjob_names_the_registry_the_signer_signs_for(self):
        """PUBLISH_REGISTRY (P1's `sign` requires it): the CronJob's value is signer.py's, the parent of every
        repository it checks; signer.py refuses a run whose environment names another."""
        env = {e["name"]: e.get("value") for e in self.pod["containers"][0]["env"]}
        self.assertEqual(env["PUBLISH_REGISTRY"], signer.PUBLISH_REGISTRY)
        self.assertEqual({r.rpartition("/")[0] for r in signer.REPOSITORIES}, {signer.PUBLISH_REGISTRY})

    def test_every_secret_the_signer_mounts_is_one_the_credentials_unit_makes(self):
        """Each secret volume names a Secret the credentials unit produces, and each key the pod reads is one that
        Secret holds: the registry password too, since the unsuspend PR added its ExternalSecret."""
        made = {}
        for d in self.docs["credentials/secrets.yaml"]:
            if d["kind"] == "ExternalSecret":
                made[d["spec"]["target"]["name"]] = {x["secretKey"] for x in d["spec"]["data"]}
            elif d["kind"] == "Certificate":
                made[d["spec"]["secretName"]] = {"ca.crt", "tls.crt", "tls.key"}
        self.assertEqual(made.get(HELD_SECRET), {"password"})
        producers = made
        c = self.pod["containers"][0]
        env = {e["name"]: e["value"] for e in c["env"]}
        mounts = {m["name"]: m["mountPath"] for m in c["volumeMounts"]}
        volumes = {v["name"]: v["secret"] for v in self.pod["volumes"] if "secret" in v}
        self.assertEqual(sorted(s["secretName"] for s in volumes.values()), sorted(producers))
        read = set()
        for vol, secret in volumes.items():
            keys = producers[secret["secretName"]]
            items = {i["path"]: i["key"] for i in secret.get("items") or []}
            self.assertLessEqual(set(items.values()), keys, vol)
            # VAULT_CACERT and FORGE_CACERT name the same file (the ailab CA): one file per volume, not one variable.
            files = sorted({path[len(mounts[vol]) + 1:] for path in env.values() if path.startswith(mounts[vol] + "/")})
            self.assertEqual(len(files), 1, f"{vol}: the variables name exactly one file in it")
            if items:
                self.assertIn(files[0], items, f"{vol}: the file the pod reads is projected")
            self.assertIn(items.get(files[0], files[0]), keys, vol)
            read.add(vol)
        self.assertEqual(read, {"openbao-ca", "forge", "registry"})

    def test_the_store_asks_only_for_c7s_audience(self):
        store = [d for d in self.docs["credentials/secrets.yaml"] if d["kind"] == "SecretStore"][0]
        ref = store["spec"]["provider"]["vault"]["auth"]["kubernetes"]
        self.assertEqual((ref["role"], ref["serviceAccountRef"]),
                         ("workbricks-release-secrets", {"name": "release-secrets", "audiences": ["openbao-workbricks-release-secrets"]}))

    def test_the_signer_mounts_what_it_reads(self):
        env = {e["name"]: e["value"] for e in self.pod["containers"][0]["env"]}
        mounts = [m["mountPath"] for m in self.pod["containers"][0]["volumeMounts"]]
        for var in ("FORGE_TOKEN_FILE", "FORGE_CACERT", "REGISTRY_PASSWORD_FILE", "VAULT_CACERT", "VAULT_JWT_FILE",
                    "COSIGN"):
            self.assertTrue(any(env[var].startswith(m + "/") for m in mounts), var)
        gen = self.docs["kustomization.yaml"][0]["configMapGenerator"][0]
        self.assertEqual(gen["namespace"], "workbricks-release")
        self.assertEqual(sorted(Path(f).name for f in gen["files"]), sorted(["signer.py", *signer.KEY_FILES.values()]))

    def test_the_credentials_are_a_unit_of_their_own_that_never_waits(self):
        """An ExternalSecret stays not Ready until C6 exists: under workbricks-release's wait it would fail every
        reconcile, so the credentials are their own unit, wait: false, as strive-pg-harness and relay-budget-credentials."""
        creds, release = flux_unit("workbricks-release-credentials"), flux_unit("workbricks-release")
        self.assertEqual(creds["spec"]["path"], "./kubernetes/apps/infrastructure/workbricks-release/credentials")
        self.assertIs(creds["spec"]["wait"], False)
        self.assertEqual([d["name"] for d in creds["spec"]["dependsOn"]], ["external-secrets", "cert-manager-config"])
        self.assertIs(release["spec"]["wait"], True)
        self.assertNotIn("workbricks-release-credentials", [d["name"] for d in release["spec"]["dependsOn"]])
        kinds = sorted((d["kind"], d["metadata"]["name"]) for d in self.docs["credentials/secrets.yaml"])
        self.assertEqual(kinds, [("Certificate", "workbricks-release-openbao-ca"),
                                 ("ExternalSecret", "workbricks-release-forge"),
                                 ("ExternalSecret", "workbricks-release-registry"),
                                 ("SecretStore", "workbricks-release-store")])
        self.assertEqual({d["metadata"]["namespace"] for d in self.docs["credentials/secrets.yaml"]}, {"workbricks-release"})
        # secrets.yaml, and C6's seed Role (get + delete on the one seed name, for the forge store; ADR 0051)
        self.assertEqual(unit_files(RELEASE / "credentials"), {(RELEASE / "credentials" / f).resolve()
                                                              for f in ("secrets.yaml", "forge-seed.yaml")})
        # Nothing the release unit renders waits on ESO or cert-manager: no object of theirs, in any file it lists.
        groups = {d["apiVersion"].split("/")[0] for f in unit_files(RELEASE) if f.suffix == ".yaml"
                  for d in yaml.safe_load_all(f.read_text()) if d}
        self.assertFalse({g for g in groups if g.endswith(("external-secrets.io", "cert-manager.io"))}, groups)

    def test_every_copy_of_a_pinned_key_is_identical(self):
        for name in signer.KEY_FILES.values():
            ours = (RELEASE / "keys" / name).read_bytes()
            signer.pem_der(ours.decode())
            for other in ROOT.glob(f"docs/keys/{name}"):
                self.assertEqual(other.read_bytes(), ours, other)


# The registry credential (C5), HELD until the unsuspend PR, which added its one producer and reader. The names keep
# "held": the checks below now pin that producer as the only one.
HELD_SECRET = "workbricks-release-registry"
HELD_COPY = "workbricks/release/registry"
REGISTRY_ES = ("kubernetes/apps/infrastructure/workbricks-release/credentials",
               ("ExternalSecret", "workbricks-release", HELD_SECRET))
CREDENTIALS = RELEASE / "credentials" / "secrets.yaml"
PROVISION = ROOT / "kubernetes/apps/infrastructure/security/openbao/workbricks-c1-provision-job.yaml"


def repo_files() -> list[Path]:
    """Every file in the repository: git's index when there is one, else the tree without .git."""
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], check=True, capture_output=True).stdout
        return [ROOT / p for p in out.decode().split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        return [p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.relative_to(ROOT).parts]


def holding(needle: str) -> set[str]:
    """The files that contain needle, outside docs/ (prose) and scripts/tests/ (tests): what could deploy or run it."""
    found = set()
    for path in repo_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(("docs/", "scripts/tests/")) or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if needle in text:
            found.add(rel)
    return found


_MP = importlib.util.spec_from_file_location("workbricks_held_manifest_paths", ROOT / "scripts" / "manifest-paths.py")
manifest_paths = importlib.util.module_from_spec(_MP)
sys.modules[_MP.name] = manifest_paths
_MP.loader.exec_module(manifest_paths)

RELEASE_ROLE = "workbricks-release-secrets"
#: The one object a render may hold the copy's path in: the provision Job's script, which writes the copy (PR i).
COPY_WRITER = ("ConfigMap", "openbao", "openbao-workbricks-c1-provision-script")
#: Flux unit fields that change a render after kustomize build: the check cannot follow them, so a unit using one fails.
FLUX_TRANSFORMS = ("postBuild", "patches", "components", "namePrefix", "nameSuffix")
ESO = "external-secrets.io/"


def kustomize_image() -> str:
    """The kustomize image scripts/manifest-lint.sh pins: one pin for both."""
    (image,) = re.findall(r'^KUSTOMIZE_IMAGE="([^"]+)"$', (ROOT / "scripts" / "manifest-lint.sh").read_text(), re.M)
    return image


def _manifests(text: str) -> list[dict]:
    return _inlined(yaml.safe_load_all(text))


def _inlined(docs) -> list[dict]:
    """The objects of docs as kustomize reads them: a kind ending in List stands for its items, nested ones too."""
    out = []
    for d in docs:
        if isinstance(d, dict) and str(d.get("kind", "")).endswith("List") and isinstance(d.get("items"), list):
            out += _inlined(d["items"])
        elif isinstance(d, dict):
            out.append(d)
    return out


def _has_kustomization(directory: Path) -> bool:
    return any((directory / n).is_file() for n in manifest_paths._KUSTOMIZATION_FILENAMES)


def _flux_generated(directory: Path, found: list[Path]) -> None:
    """The resources of the kustomization Flux generates for a directory without one: each manifest file, walking
    down, except that a subdirectory with its own kustomization file is one resource, built with its transforms."""
    for entry in sorted(directory.iterdir()):
        if entry.is_dir() and _has_kustomization(entry):
            found.append(entry)
        elif entry.is_dir():
            _flux_generated(entry, found)
        elif entry.suffix in (".yaml", ".yml", ".json"):
            found.append(entry)


def build_units(root: Path, paths: list[str]) -> dict[str, list[dict]]:
    """Each path's render, all in one container of scripts/manifest-lint.sh's pinned image, the tree mounted read-only.
    A directory with a kustomization file is built as manifest-lint.sh builds it; one without is built as Flux builds
    it, from the kustomization Flux generates for it, so kustomize turns a List into its items there too."""
    root = root.resolve()
    targets = []
    for p in paths:
        target = (root / p).resolve()
        if not target.is_relative_to(root) or not target.is_dir():
            raise AssertionError(f"unit path {p} is not a directory of this tree")
        if _has_kustomization(target):
            targets.append(target.relative_to(root).as_posix() or ".")
        else:
            found = []
            _flux_generated(target, found)
            targets.append([f.relative_to(root).as_posix() for f in found])
    return dict(zip(paths, build_dirs(root, targets), strict=True))


def build_dirs(root: Path, targets: list) -> list[list[dict]]:
    """kustomize build of each target: a directory of the tree, or a list of the tree's paths, the resources of a
    generated kustomization, built without kustomize's load restriction as Flux builds every unit."""
    if not shutil.which("docker"):
        raise AssertionError("docker is required: the held check scans the units as kustomize renders them")
    with tempfile.TemporaryDirectory() as tmp:
        args = []
        for i, t in enumerate(targets, 1):
            if isinstance(t, list):
                Path(tmp, f"gen{i}").mkdir()
                Path(tmp, f"gen{i}", "kustomization.yaml").write_text(yaml.safe_dump({
                    "apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
                    "resources": [f"../../work/{r}" for r in t]}))
                t = f"/out/gen{i}"
            args.append(t)
        r = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
             "-v", f"{root}:/work:ro", "-v", f"{tmp}:/out", "-w", "/work", "--entrypoint", "sh",
             kustomize_image(), "-c", 'set -e; i=0; for p; do i=$((i+1)); f=; case "$p" in /out/*) '
             'f=--load-restrictor=LoadRestrictionsNone;; esac; kustomize build $f "$p" >"/out/$i.yaml"; done',
             "sh", *args], capture_output=True, text=True, timeout=900)
        if r.returncode:
            raise AssertionError(f"kustomize build failed ({r.returncode}): {r.stderr[-3000:]}")
        return [_manifests(Path(tmp, f"{i}.yaml").read_text()) for i in range(1, len(targets) + 1)]


def _unit_key(path: str) -> str:
    return os.path.normpath(path.removeprefix("./"))


def render_units(root: Path = ROOT) -> dict[str, list[dict]]:
    """Every object the Flux units of root's kubernetes/apps/clusters/ai apply from this repository, by unit path: the
    units manifest-paths.py finds (the ones manifest-lint.sh builds), the bootstrap unit in flux-system/ (the
    clusters/ai directory itself), and every local unit any render declares, until no render names a new one."""
    cluster_ai = root / "kubernetes" / "apps" / "clusters" / "ai"
    sources = manifest_paths.declared_git_repositories(cluster_ai)
    with contextlib.redirect_stderr(io.StringIO()):
        todo = list(manifest_paths.discover_paths(cluster_ai))
    seeds = [(f.relative_to(root).as_posix(), d) for f in sorted((cluster_ai / "flux-system").glob("*.yaml"))
             for d in _manifests(f.read_text())]
    todo += [p for where, d in seeds if (p := _local_unit_path(d, sources, where))]
    rendered: dict[str, list[dict]] = {}
    while todo:
        batch = sorted({_unit_key(p) for p in todo} - rendered.keys())
        todo = []
        rendered.update(build_units(root, batch))
        todo += [p for unit in batch for d in rendered[unit] if (p := _local_unit_path(d, sources, unit))]
    return rendered


def _local_unit_path(d: dict, sources, where: str) -> str | None:
    """A Flux Kustomization's path when it applies this repository (spec.path defaults to its root, as in Flux); a
    unit that transforms its render in Flux fails."""
    if not str(d.get("apiVersion", "")).startswith("kustomize.toolkit.fluxcd.io/") or d.get("kind") != "Kustomization":
        return None
    where = f"{where}: Kustomization {(d.get('metadata') or {}).get('name')}"
    verdict, _, _ = manifest_paths._resolve_source(d, sources, where)
    if verdict != "local":
        return None
    used = [k for k in FLUX_TRANSFORMS if k in (d.get("spec") or {})]
    if used:
        raise AssertionError(f"{where} transforms its render in Flux ({used}): the held check cannot follow that")
    return (d.get("spec") or {}).get("path") or "./"


def _parts(key) -> tuple:
    """A vault path as the store reads it: no empty or '.' segments, no 'af' mount, no KV v2 'data' segment."""
    parts = [p for p in str(key).split("/") if p not in ("", ".")]
    for prefix in ("af", "data"):
        if parts[:1] == [prefix]:
            parts = parts[1:]
    return tuple(parts)


REGISTRY_KEY = _parts(HELD_COPY)


def reaches_copy(key) -> bool:
    return _parts(key)[:len(REGISTRY_KEY)] == REGISTRY_KEY


def find_reaches_copy(find: dict) -> bool:
    """A dataFrom.find lists every key under its path (the store's root when none) and keeps the ones its name regexp
    or tags match. It reaches the copy unless its path is elsewhere: whatever the regexp, since External Secrets
    evaluates it with Go's regexp, which Python's re does not reproduce (POSIX classes, for one)."""
    path = _parts(find.get("path") or "")
    return path[:len(REGISTRY_KEY)] == REGISTRY_KEY[:len(path)]


def _objects(rendered: dict[str, list[dict]]):
    for unit, docs in sorted(rendered.items()):
        for d in docs:
            yield unit, d


def _ident(d: dict) -> tuple:
    m = d.get("metadata") or {}
    return d.get("kind"), m.get("namespace"), m.get("name")


def _eso_spec(d: dict) -> dict:
    spec = d.get("spec") or {}
    return (spec.get("externalSecretSpec") or {}) if d.get("kind") == "ClusterExternalSecret" else spec


def held_producers(rendered) -> list:
    """External Secrets objects that make Secret workbricks-release-registry, or push to the copy."""
    found = []
    for unit, d in _objects(rendered):
        if not str(d.get("apiVersion", "")).startswith(ESO):
            continue
        spec, kind, name = _eso_spec(d), d.get("kind"), (d.get("metadata") or {}).get("name")
        if kind in ("ExternalSecret", "ClusterExternalSecret"):
            made = (spec.get("target") or {}).get("name") or (
                (d.get("spec") or {}).get("externalSecretName") if kind == "ClusterExternalSecret" else None) or name
            if made == HELD_SECRET:
                found.append((unit, _ident(d)))
        elif kind in ("PushSecret", "ClusterPushSecret"):
            s = d.get("spec") or {}
            s = (s.get("pushSecretSpec") or {}) if kind == "ClusterPushSecret" else s
            pushed = [((x.get("match") or {}).get("remoteRef") or {}).get("remoteKey") for x in s.get("data") or []]
            if ((s.get("selector") or {}).get("secret") or {}).get("name") == HELD_SECRET or any(
                    k and reaches_copy(k) for k in pushed):
                found.append((unit, _ident(d)))
    return found


def held_readers(rendered) -> list:
    """External Secrets objects whose data or dataFrom (key, extract, find) reaches the copy, or that take data from a
    generator which may: one not rendered, a VaultDynamicSecret whose path reaches the copy, or a kind not known to
    read nothing (only Password and UUID are)."""
    generators = {_ident(d): d for _, d in _objects(rendered)
                  if str(d.get("apiVersion", "")).startswith("generators.external-secrets.io/")}

    def risky(ref, ns):
        g = generators.get((ref.get("kind"), None if ref.get("kind") == "ClusterGenerator" else ns, ref.get("name")))
        if g is None:
            return True
        kind = (g.get("spec") or {}).get("kind") if g["kind"] == "ClusterGenerator" else g["kind"]
        if kind == "VaultDynamicSecret" and g["kind"] == "VaultDynamicSecret":
            return reaches_copy((g.get("spec") or {}).get("path", ""))
        return kind not in ("Password", "UUID")
    found = []
    for unit, d in _objects(rendered):
        if not str(d.get("apiVersion", "")).startswith(ESO) or d.get("kind") not in ("ExternalSecret", "ClusterExternalSecret"):
            continue
        spec = _eso_spec(d)
        keys = [(x.get("remoteRef") or {}).get("key") for x in spec.get("data") or []]
        keys += [(x.get("extract") or {}).get("key") for x in spec.get("dataFrom") or []]
        ns = (d.get("metadata") or {}).get("namespace")
        generated = [x for x in [*(spec.get("data") or []), *(spec.get("dataFrom") or [])]
                     if (ref := (x.get("sourceRef") or {}).get("generatorRef")) and risky(ref, ns)]
        if generated or any(k is not None and reaches_copy(k) for k in keys) or any(
                "find" in x and find_reaches_copy(x["find"] or {}) for x in spec.get("dataFrom") or []):
            found.append((unit, _ident(d)))
    return found


def copy_namers(rendered) -> list:
    """Objects other than the provision script whose render names the copy's path."""
    return [(unit, _ident(d)) for unit, d in _objects(rendered)
            if _ident(d) != COPY_WRITER and HELD_COPY in _squashed(json.dumps(d))]


def _squashed(text: str) -> str:
    return re.sub(r"/(?:\.?/)+", "/", text)


def unreadable(rendered) -> list:
    """SOPS-encrypted documents other than a plaintext-kind core Secret: Flux decrypts and applies them, the check
    cannot read them (sops' default encrypts every value, apiVersion and kind included)."""
    return [(unit, _ident(d)) for unit, d in _objects(rendered)
            if "sops" in d and (d.get("apiVersion"), d.get("kind")) != ("v1", "Secret")]


def _roles(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "role" and isinstance(v, str):
                yield v
            yield from _roles(v)
    elif isinstance(node, list):
        for v in node:
            yield from _roles(v)


def release_stores(rendered) -> list:
    """Rendered objects that log in with the workbricks-release-secrets role (a `role` field naming it, at any depth):
    stores, and generators such as VaultDynamicSecret, which carry a vault provider of their own."""
    return [(unit, _ident(d)) for unit, d in _objects(rendered) if RELEASE_ROLE in _roles(d.get("spec"))]

class RegistryCredential(unittest.TestCase):
    """The zot user workbricks-ci's password (write on workbricks/**) reaches the cluster through one object only:
    ExternalSecret workbricks-release-registry in credentials/secrets.yaml, added by the unsuspend PR (it was held
    until then, against the operator's hold on the registry push credential). Nothing else makes that Secret or reads
    the provision Job's copy, and the External Secrets objects that can use release-secrets' store read exactly the
    forge token and the registry password, by name, with no dataFrom."""

    def test_only_the_registry_external_secret_makes_the_registry_secret(self):
        cron = RELEASE / "signer-cronjob.yaml"
        # The CronJob names it once, as the secret of its `registry` volume (a consumer); credentials/secrets.yaml
        # names it as its ExternalSecret's name and target (the producer).
        self.assertEqual(holding(HELD_SECRET), {cron.relative_to(ROOT).as_posix(), CREDENTIALS.relative_to(ROOT).as_posix()})
        self.assertEqual(cron.read_text().count(HELD_SECRET), 1)
        (pod,) = [d["spec"]["jobTemplate"]["spec"]["template"]["spec"] for d in yaml.safe_load_all(cron.read_text()) if d]
        self.assertEqual([v["name"] for v in pod["volumes"] if v.get("secret", {}).get("secretName") == HELD_SECRET],
                         ["registry"])
        made = [d for d in self._docs(CREDENTIALS) if HELD_SECRET in json.dumps(d)]
        self.assertEqual([(d["kind"], d["metadata"]["name"], d["spec"]["target"]) for d in made],
                         [("ExternalSecret", HELD_SECRET, {"name": HELD_SECRET, "creationPolicy": "Owner"})])

    def test_only_the_provision_job_and_the_registry_external_secret_name_the_copy(self):
        # The provision Job writes the copy (PR i); the registry ExternalSecret reads it.
        self.assertEqual(holding(HELD_COPY), {PROVISION.relative_to(ROOT).as_posix(), CREDENTIALS.relative_to(ROOT).as_posix()})
        # release-secrets may read all of af/workbricks/release/*, so a dataFrom (extract, find) through any store
        # could reach the copy without naming it: every External Secrets object reads named keys, and the ones
        # that can use release-secrets' store read the forge token and the registry password alone.
        objects = [(path, d) for path in repo_files()
                   if path.suffix in (".yaml", ".yml") and path.relative_to(ROOT).parts[0] == "kubernetes"
                   for d in self._docs(path)
                   if str(d.get("apiVersion", "")).startswith("external-secrets.io/")
                   and d.get("kind") in ("ExternalSecret", "ClusterExternalSecret", "PushSecret")]
        self.assertTrue(objects, "no ExternalSecret found: the scan is vacuous")
        release = []
        for path, d in objects:
            spec = d.get("spec") or {}
            if d["kind"] == "ClusterExternalSecret":
                spec = spec.get("externalSecretSpec") or {}
            store = (spec.get("secretStoreRef") or {}).get("name")
            if store == "workbricks-release-store" or (d.get("metadata") or {}).get("namespace") == "workbricks-release":
                self.assertEqual(d["kind"], "ExternalSecret", path)
                self.assertNotIn("dataFrom", spec, path)
                release.append((path.relative_to(ROOT).as_posix(), d["metadata"]["name"],
                                sorted((x["secretKey"], x["remoteRef"]["key"], x["remoteRef"].get("property"))
                                       for x in spec["data"])))
        creds = CREDENTIALS.relative_to(ROOT).as_posix()
        self.assertEqual(sorted(release), [
            (creds, "workbricks-release-forge", [("token", "workbricks/release/forge", "token")]),
            (creds, HELD_SECRET, [("password", HELD_COPY, "password")]),
        ])

    @staticmethod
    def _docs(path: Path) -> list[dict]:
        try:
            return _inlined(yaml.safe_load_all(path.read_text(encoding="utf-8")))
        except (yaml.YAMLError, UnicodeDecodeError):
            return []


class RegistryCredentialRendered(unittest.TestCase):
    """RegistryCredential on what Flux applies, not the files.

    The rendered checks scan what Flux applies, not the files: every local unit under kubernetes/apps/clusters/ai
    (manifest-paths.py's, the bootstrap unit, and any unit a render declares), built by manifest-lint.sh's pinned
    kustomize, so a namespace transformer, a replacement, a patch or a unit path outside kubernetes/ is seen as
    applied (a unit path without a kustomization file as Flux generates one). A unit whose Flux object transforms its render further (postBuild substitution, patches, components,
    a name prefix or suffix) fails rather than being guessed at. NOT covered: the other repositories' units
    (platform, trueswarm and the rest, which manifest-paths.py excludes), Helm charts, objects a controller or a Job
    creates at run time (except by the copy's path appearing in their render), and a vault path spelled in a way
    the path normalisation (empty and '.' segments, the 'af' mount, KV v2 'data') does not undo. A SOPS-encrypted
    document other than a core Secret fails, as does any dataFrom.find whose path holds the copy, whatever its
    regexp, and any generator."""

    @classmethod
    def setUpClass(cls):
        cls.rendered = render_units()

    def test_the_render_covers_every_unit_manifest_lint_builds(self):
        with contextlib.redirect_stderr(io.StringIO()):
            built = {_unit_key(p) for p in manifest_paths.discover_paths()}
        self.assertLessEqual(built | {"kubernetes/apps/clusters/ai"}, self.rendered.keys())
        self.assertIn(("SecretStore", "workbricks-release", "workbricks-release-store"),
                      [_ident(d) for _, d in _objects(self.rendered)], "the scan is vacuous")

    def test_only_the_registry_external_secret_makes_the_registry_secret(self):
        self.assertEqual(held_producers(self.rendered), [REGISTRY_ES])

    def test_only_the_registry_external_secret_reaches_the_registry_copy(self):
        self.assertEqual(held_readers(self.rendered), [REGISTRY_ES])

    def test_only_the_provision_script_and_the_registry_external_secret_name_the_copy_in_any_render(self):
        self.assertEqual(copy_namers(self.rendered), [REGISTRY_ES])
        self.assertIn(COPY_WRITER, [_ident(d) for _, d in _objects(self.rendered) if HELD_COPY in json.dumps(d)])

    def test_every_rendered_external_secrets_object_is_readable(self):
        self.assertEqual(unreadable(self.rendered), [])

    def test_exactly_one_store_logs_in_as_release_secrets(self):
        self.assertEqual(release_stores(self.rendered),
                         [("kubernetes/apps/infrastructure/workbricks-release/credentials",
                           ("SecretStore", "workbricks-release", "workbricks-release-store"))])



class HeldCheckCases(unittest.TestCase):
    """The rendered checks on the shapes a review found them blind to."""

    @staticmethod
    def es(**spec):
        return {"apiVersion": "external-secrets.io/v1", "kind": "ExternalSecret",
                "metadata": {"name": "x", "namespace": "workbricks-release"},
                "spec": {"secretStoreRef": {"name": "workbricks-release-store", "kind": "SecretStore"}, **spec}}

    def test_a_find_reaches_the_copy_whatever_its_regexp(self):
        # Go's regexp matches this POSIX class against the copy's path; Python's re reads it otherwise.
        for find in ({"name": {"regexp": "^[[:alpha:]/]+$"}}, {"path": "workbricks/release", "name": {"regexp": "^$"}},
                     {"path": "workbricks", "tags": {"a": "b"}}, {}):
            self.assertTrue(find_reaches_copy(find), find)
        self.assertFalse(find_reaches_copy({"path": "workbricks/release/forge"}))
        self.assertEqual(len(held_readers({"u": [self.es(dataFrom=[{"find": {"name": {"regexp": "^[[:alpha:]/]+$"}}}])]})), 1)

    def test_a_generator_is_a_reader_and_its_role_counts(self):
        gen = {"apiVersion": "generators.external-secrets.io/v1alpha1", "kind": "VaultDynamicSecret",
               "metadata": {"name": "g", "namespace": "workbricks-release"},
               "spec": {"path": "af/data/workbricks/release//registry", "method": "GET",
                        "provider": {"auth": {"kubernetes": {"role": RELEASE_ROLE}}}}}
        use = self.es(dataFrom=[{"sourceRef": {"generatorRef": {"kind": "VaultDynamicSecret", "name": "g"}}}])
        rendered = {"u": [gen, use]}
        self.assertEqual(held_readers(rendered), [("u", _ident(use))])
        elsewhere = copy.deepcopy(gen)
        elsewhere["spec"]["path"] = "af/data/relay/escrow"
        self.assertEqual(held_readers({"u": [elsewhere, use]}), [], "a VaultDynamicSecret on another path reads no copy")
        self.assertEqual(held_readers({"u": [use]}), [("u", _ident(use))], "an unrendered generator may read anything")
        pw = {"apiVersion": "generators.external-secrets.io/v1alpha1", "kind": "Password",
              "metadata": {"name": "g", "namespace": "workbricks-release"}, "spec": {"length": 32}}
        by_pw = self.es(dataFrom=[{"sourceRef": {"generatorRef": {"kind": "Password", "name": "g"}}}])
        self.assertEqual(held_readers({"u": [pw, by_pw]}), [], "a Password generator reads nothing")
        self.assertEqual(release_stores(rendered), [("u", _ident(gen))])
        self.assertEqual(copy_namers(rendered), [("u", _ident(gen))], "the doubled slash is undone")

    def test_a_cluster_push_secret_to_the_copy_is_a_producer(self):
        cps = {"apiVersion": "external-secrets.io/v1alpha1", "kind": "ClusterPushSecret", "metadata": {"name": "c"},
               "spec": {"pushSecretSpec": {"data": [{"match": {"remoteRef": {"remoteKey": "af/workbricks/release/registry"}}}]}}}
        self.assertEqual(held_producers({"u": [cps]}), [("u", _ident(cps))])

    def test_an_encrypted_document_fails_unless_it_is_a_core_secret(self):
        enc = {"apiVersion": "ENC[AES256_GCM,data:x]", "kind": "ENC[AES256_GCM,data:y]", "sops": {"age": []}}
        secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "s"}, "data": {"k": "ENC[...]"}, "sops": {}}
        self.assertEqual(unreadable({"u": [enc, secret]}), [("u", _ident(enc))])

    def test_a_flux_generated_unit_builds_a_nested_kustomization_with_its_transforms(self):
        """A unit path without a kustomization file: its plain manifests are read, and a subdirectory with its own
        kustomization file is built, so a replacement there that turns the forge key into the registry key is seen."""
        with tempfile.TemporaryDirectory() as tmp:
            held = Path(tmp, "held")
            (held / "sub").mkdir(parents=True)
            plain = self.es(target={"name": "plain"})
            plain["metadata"]["name"] = "plain"
            (held / "plain.yaml").write_text(yaml.safe_dump(plain))
            (held / "sub" / "es.yaml").write_text(yaml.safe_dump_all([
                {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "src"}, "data": {"part": "registry"}},
                self.es(data=[{"secretKey": "p", "remoteRef": {"key": "workbricks/release/forge"}}])]))
            (held / "sub" / "kustomization.yaml").write_text(yaml.safe_dump({
                "resources": ["es.yaml"],
                "replacements": [{"source": {"kind": "ConfigMap", "name": "src", "fieldPath": "data.part"},
                                  "targets": [{"select": {"kind": "ExternalSecret"},
                                               "fieldPaths": ["spec.data.0.remoteRef.key"],
                                               "options": {"delimiter": "/", "index": 2}}]}]}))
            rendered = build_units(Path(tmp), ["held"])
        self.assertEqual(sorted(d["kind"] for d in rendered["held"]), ["ConfigMap", "ExternalSecret", "ExternalSecret"])
        self.assertEqual(held_readers(rendered), [("held", ("ExternalSecret", "workbricks-release", "x"))])

    @staticmethod
    def _listed(*docs) -> tuple[dict, list[dict]]:
        """docs in the one file of a unit path without a kustomization file: its render, and the file check's read."""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "held").mkdir()
            Path(tmp, "held", "listed.yaml").write_text(yaml.safe_dump_all(docs))
            return build_units(Path(tmp), ["held"]), RegistryCredential._docs(Path(tmp, "held", "listed.yaml"))

    def test_a_list_wrapped_reader_in_a_flux_generated_unit_is_seen(self):
        """Flux builds a unit path without a kustomization file with kustomize, which applies a List's items."""
        reader = self.es(dataFrom=[{"find": {"path": "workbricks/release", "name": {"regexp": ".*"}}}])
        rendered, docs = self._listed({"apiVersion": "v1", "kind": "List", "items": [reader]})
        self.assertEqual(held_readers(rendered), [("held", _ident(reader))])
        self.assertEqual(docs, [reader])

    def test_a_list_wrapped_second_release_store_in_a_flux_generated_unit_is_seen(self):
        """Any kind ending in List, nested too: kustomize inlines the items of each until none is left."""
        store = {"apiVersion": "external-secrets.io/v1", "kind": "SecretStore",
                 "metadata": {"name": "second", "namespace": "workbricks-release"},
                 "spec": {"provider": {"vault": {"server": "http://openbao.openbao.svc:8200", "path": "af",
                                                 "auth": {"kubernetes": {"mountPath": "kubernetes",
                                                                         "role": RELEASE_ROLE}}}}}}
        rendered, docs = self._listed({"apiVersion": "v1", "kind": "List", "items": [
            {"apiVersion": "external-secrets.io/v1", "kind": "SecretStoreList", "items": [store]}]})
        self.assertEqual(release_stores(rendered), [("held", _ident(store))])
        self.assertEqual(docs, [store])


class _Redirecting(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        _Redirecting.seen.append((self.path, self.headers.get("X-Vault-Token")))
        if self.path.startswith("/v1/"):
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
        else:
            self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class _Listing(http.server.BaseHTTPRequestHandler):
    """A forge that answers the repository read and one page of a listing with its X-Total-Count."""

    def do_GET(self):
        body = json.dumps({"permissions": READER} if self.path == "/api/v1/repos/cchifor/workbricks"
                          else [review(47, rid=10)]).encode()
        self.send_response(200)
        if "/reviews" in self.path:
            self.send_header("X-Total-Count", "3")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Clients(unittest.TestCase):
    def test_the_forge_reads_a_listings_total_from_its_header(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), _Listing)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            forge = signer.Forge(f"http://127.0.0.1:{server.server_port}", "t")
            value, total = forge.page("/repos/cchifor/workbricks/pulls/1/reviews?limit=50&page=1")
            self.assertEqual(([r["id"] for r in value], total), ([10], 3))
            self.assertEqual(forge.page("/repos/cchifor/workbricks")[1], None)
        finally:
            server.shutdown()
            server.server_close()

    def test_the_vault_never_follows_a_redirect_with_its_token(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), _Redirecting)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            vault = signer.Vault(f"http://127.0.0.1:{server.server_port}", None)
            vault.token = "s.secret"
            with self.assertRaises(signer.Refused) as cm:
                vault.call("GET", "transit/keys/workbricks-c1-image")
            self.assertIn("answered 307", str(cm.exception))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(_Redirecting.seen, [("/v1/transit/keys/workbricks-c1-image", "s.secret")])
        handlers = vault._open.__self__.handlers
        self.assertTrue(any(isinstance(h, signer._NoRedirect) for h in handlers))
        https = [h for h in handlers if isinstance(h, signer.urllib.request.HTTPSHandler)]
        self.assertEqual([h._context for h in https], [vault._ctx])

    def test_the_forge_verifies_tls_against_the_ca_it_is_given_and_no_other(self):
        """Condition 8: the forge's opener verifies the peer and its name, against the file given alone (here the
        repository's copy of the ailab root, the CA the CronJob's FORGE_CACERT holds), never a system CA."""
        ca = ROOT / "ansible" / "roles" / "openbao_agent" / "files" / "ailab-root-ca.crt"
        with unittest.mock.patch.object(signer.Forge, "api", lambda self, path: {
                "permissions": {"pull": True, "push": False, "admin": False}}):
            forge = signer.Forge("https://gitea-tls.gitea.svc.cluster.local:3443", "t", cafile=str(ca))
        handlers = forge._open.__self__.handlers
        self.assertTrue(any(isinstance(h, signer._NoRedirect) for h in handlers))
        https = [h for h in handlers if isinstance(h, signer.urllib.request.HTTPSHandler)]
        self.assertEqual([h._context for h in https], [forge._ctx])
        self.assertEqual((forge._ctx.verify_mode, forge._ctx.check_hostname), (signer.ssl.CERT_REQUIRED, True))
        self.assertEqual([c["subject"] for c in forge._ctx.get_ca_certs()], [((("commonName", "ailab-root-ca"),),)],
                         "the CA given, and no system CA")

    def test_the_registry_is_asked_for_images_and_indexes(self):
        seen = []

        def open_(req, timeout):
            seen.append(req.get_header("Accept"))
            raise signer.urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
        with self.assertRaises(signer.Refused):
            signer.manifest_digest("registry.chifor.me/workbricks/sandbox", DIGESTS["sandbox"],
                                   opener=types.SimpleNamespace(open=open_))
        self.assertEqual([t.strip() for t in seen[0].split(",")], [
            "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json",
            "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"])


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Backlog(unittest.TestCase):
    """sign_backlog: which runs are reported, skipped or signed, and when it stops."""

    def setUp(self):
        self.clock, self.old_budget = Clock(), signer.BUDGET
        signer.BUDGET = signer.Budget(signer.BUDGET_SECONDS, now=self.clock)

    def tearDown(self):
        signer.BUDGET = self.old_budget

    def two_runs(self):
        """World with an older run RUN - 5 (same commit, its own job) before RUN."""
        w = world()
        runs = w["/repos/cchifor/workbricks/actions/runs"]["workflow_runs"]
        runs.append(dict(runs[1], id=RUN - 5))
        w[f"/repos/cchifor/workbricks/actions/runs/{RUN - 5}/jobs"] = {"jobs": [dict(
            w[f"/repos/cchifor/workbricks/actions/runs/{RUN}/jobs"]["jobs"][0], id=JOB - 5)]}
        w[f"/repos/cchifor/workbricks/actions/jobs/{JOB - 5}/logs"] = log()
        return w

    def go(self, routes, sign_run=None, is_signed=lambda *a: False, registry=registry_ok):
        report, signed_runs = {"signed": [], "refused": [], "skipped": []}, []

        def default_sign(plan, unsigned):
            signed_runs.append(plan["run"])
            return [f"{r}@{d}" for r, d, _ in unsigned]
        signer.sign_backlog(FakeForge(routes), report, "/tools/cosign", ["k"], sign_run or default_sign,
                            registry_check=registry, is_signed=is_signed)
        return report, signed_runs

    def test_the_oldest_unsigned_run_is_signed_and_nothing_more(self):
        report, signed_runs = self.go(self.two_runs())
        self.assertEqual(signed_runs, [RUN - 5])
        self.assertEqual(([s["run"] for s in report["signed"]], report["refused"]), ([RUN - 5], []))

    def test_any_error_in_one_runs_checks_is_reported_and_the_next_run_checked(self):
        errors = [subprocess.TimeoutExpired(["cosign"], 45), ValueError("Expecting value"), KeyError("sha"),
                  TypeError("'NoneType' object is not subscriptable"), FileNotFoundError(2, "No such file", "/tools/cosign"),
                  UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")]
        for err in errors:
            calls = []

            def registry(repo, digest, err=err):
                calls.append(repo)
                if len(calls) == 1:        # the older run's first registry read
                    raise err
                return digest
            with self.subTest(err=type(err).__name__):
                report, signed_runs = self.go(self.two_runs(), registry=registry)
                self.assertEqual(signed_runs, [RUN])
                self.assertEqual(len(report["refused"]), 1)
                self.assertEqual(report["refused"][0]["run"], RUN - 5)
                self.assertTrue(report["refused"][0]["why"].startswith(type(err).__name__ + ":"), report["refused"][0])

    def test_a_failed_signing_is_reported_with_its_run_and_nothing_more_is_taken(self):
        tried = []

        def sign_run(plan, unsigned):
            tried.append(plan["run"])
            raise subprocess.TimeoutExpired(["publish_image.py"], 120)
        report, _ = self.go(self.two_runs(), sign_run=sign_run)
        self.assertEqual(tried, [RUN - 5])
        self.assertEqual(report["refused"], [{"run": RUN - 5, "why": "TimeoutExpired: Command '['publish_image.py']' "
                                                                     "timed out after 120 seconds"}])
        self.assertEqual(report["signed"], [])

    def test_a_signed_run_is_skipped(self):
        report, signed_runs = self.go(world(), is_signed=lambda *a: True)
        self.assertEqual((report["skipped"], signed_runs, report["refused"]), ([RUN], [], []))

    def test_a_run_refused_for_good_fails_the_job_only_until_a_newer_run_is_signed(self):
        """An older run that can never pass (its build ran at another commit) does not fail every scheduled Job while it
        stays among the newest LOOKBACK: once a newer run is signed, or found signed, its refusal is kept in the report
        with supersededBy and the Job passes. A refusal no newer signed run supersedes still fails the Job."""
        w = self.two_runs()
        w[f"/repos/cchifor/workbricks/actions/runs/{RUN - 5}/jobs"]["jobs"][0]["head_sha"] = OLD
        report, signed_runs = self.go(w)                       # the schedule that signs the newer run
        self.assertEqual(signed_runs, [RUN])
        self.assertEqual([(r["run"], r.get("supersededBy")) for r in report["refused"]], [(RUN - 5, RUN)])
        self.assertIn("ran at another commit", report["refused"][0]["why"])
        self.assertFalse(signer.failed(report))
        report, _ = self.go(w, is_signed=lambda *a: True)      # every later schedule: the newer run is signed
        self.assertEqual((report["skipped"], [(r["run"], r.get("supersededBy")) for r in report["refused"]]),
                         ([RUN], [(RUN - 5, RUN)]))
        self.assertFalse(signer.failed(report))
        w = self.two_runs()                                    # the NEWER run refused: nothing newer is signed
        w[f"/repos/cchifor/workbricks/actions/runs/{RUN}/jobs"]["jobs"][0]["head_sha"] = OLD
        report, _ = self.go(w, is_signed=lambda *a: True)
        self.assertEqual((report["skipped"], [(r["run"], r.get("supersededBy")) for r in report["refused"]]),
                         ([RUN - 5], [(RUN, None)]))
        self.assertTrue(signer.failed(report))

        def sign_run(plan, unsigned):                          # the newer run's signing fails: nothing supersedes
            raise subprocess.TimeoutExpired(["publish_image.py"], 120)
        w = self.two_runs()
        w[f"/repos/cchifor/workbricks/actions/runs/{RUN - 5}/jobs"]["jobs"][0]["head_sha"] = OLD
        report, _ = self.go(w, sign_run=sign_run)
        self.assertEqual([(r["run"], r.get("supersededBy")) for r in report["refused"]], [(RUN - 5, None), (RUN, None)])
        self.assertTrue(signer.failed(report))

    def test_it_stops_before_signing_when_the_budget_is_short(self):
        need = signer.LOAD_TIMEOUT + signer.SIGN_TIMEOUT * 2 + signer.REVOKE_RESERVE
        self.clock.t = signer.BUDGET_SECONDS - need + 1
        report, signed_runs = self.go(self.two_runs())
        self.assertEqual(signed_runs, [])
        self.assertEqual([r["run"] for r in report["refused"]], [RUN - 5], "the newer run is not even checked")
        self.assertIn(f"signing needs {need} s", report["refused"][0]["why"])

    def test_steps_get_what_is_left_and_none_starts_inside_the_reserve(self):
        self.assertEqual(signer.BUDGET.timeout(signer.SIGN_TIMEOUT), signer.SIGN_TIMEOUT)
        self.clock.t = signer.BUDGET_SECONDS - signer.REVOKE_RESERVE - 10
        self.assertEqual(signer.BUDGET.timeout(signer.SIGN_TIMEOUT), 10)
        self.clock.t = signer.BUDGET_SECONDS - signer.REVOKE_RESERVE
        with self.assertRaises(signer.OutOfTime):
            signer.BUDGET.timeout(signer.HTTP_TIMEOUT)


class Main(unittest.TestCase):
    def test_the_report_is_printed_whatever_fails(self):
        env = {"HOME": "/nonexistent", "SIGNER_KEYS": "/nonexistent/keys"}
        p = subprocess.run([sys.executable, "-I", str(RELEASE / "signer.py")], env=env, capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stderr.decode())
        report = json.loads(p.stdout)
        self.assertEqual((report["signed"], report["skipped"]), ([], []))
        self.assertEqual(len(report["refused"]), 1)
        self.assertTrue(report["refused"][0]["why"].startswith("FileNotFoundError:"), report)
        self.assertNotIn("Traceback", p.stderr.decode())

    def test_the_exit_code_follows_the_refusals_no_newer_run_supersedes(self):
        """main's exit: 0 when every refusal is superseded by a newer signed run, 1 when one is not."""
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "token").write_text("t")
            env = {"HOME": tmp, "SIGNER_KEYS": str(RELEASE / "keys"), "FORGE_URL": "https://forge.invalid",
                   "FORGE_TOKEN_FILE": str(Path(tmp) / "token"), "FORGE_CACERT": "/ca.crt"}
            for refused, want in (([{"run": RUN - 5, "why": "x", "supersededBy": RUN}], 0),
                                  ([{"run": RUN - 5, "why": "x", "supersededBy": RUN}, {"run": RUN, "why": "y"}], 1)):
                def fill(forge, report, *args, refused=refused, **kw):
                    report["refused"] += copy.deepcopy(refused)
                with self.subTest(want=want), unittest.mock.patch.dict(os.environ, env, clear=True), \
                        unittest.mock.patch.object(signer, "Forge", lambda base, token, cafile: None), \
                        unittest.mock.patch.object(signer, "sign_backlog", fill), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    code = signer.main()
                self.assertEqual((code, json.loads(out.getvalue())["refused"]), (want, refused))

    def test_a_run_whose_publish_registry_is_not_the_signers_fetches_and_signs_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "token").write_text("t")
            base = {"HOME": tmp, "SIGNER_KEYS": str(RELEASE / "keys"), "FORGE_URL": "https://forge.invalid",
                    "FORGE_TOKEN_FILE": str(Path(tmp) / "token"), "FORGE_CACERT": "/ca.crt"}
            for value in (None, "registry.chifor.me", "registry.chifor.me/workbricks/sandbox", "evil.example/workbricks"):
                env = base if value is None else {**base, "PUBLISH_REGISTRY": value}

                def drive(forge, report, cosign, key_paths, sign_run, **kw):
                    try:
                        sign_run({"run": RUN, "commit": SHA}, [])
                    except signer.Refused as e:
                        report["refused"].append({"run": RUN, "why": str(e)})

                def fetched(*a, **kw):
                    raise AssertionError("the pinned code was fetched")
                with self.subTest(value=value), unittest.mock.patch.dict(os.environ, env, clear=True), \
                        unittest.mock.patch.object(signer, "Forge", lambda base, token, cafile: None), \
                        unittest.mock.patch.object(signer, "fetch_pinned", fetched), \
                        unittest.mock.patch.object(signer, "sign_backlog", drive), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    code = signer.main()
                (refusal,) = json.loads(out.getvalue())["refused"]
                self.assertEqual(code, 1)
                self.assertIn("PUBLISH_REGISTRY is", refusal["why"])

    def test_a_forge_that_is_not_https_or_has_no_ca_is_refused_before_the_token_is_read(self):
        """Condition 8: the reader's token and the forge's answers never cross the LAN in plain, nor over a TLS
        verified against anything but the CA given. Refused before the token file is opened (there is none here)."""
        base = {"HOME": "/nonexistent", "SIGNER_KEYS": str(RELEASE / "keys"), "FORGE_TOKEN_FILE": "/nonexistent/token"}
        for url, cacert, why in (
                ("http://gitea-http.gitea.svc.cluster.local:3000", "/ca.crt",
                 "FORGE_URL 'http://gitea-http.gitea.svc.cluster.local:3000' is not https: the forge is read over TLS "
                 "only"),
                ("https://gitea-tls.gitea.svc.cluster.local:3443", "",
                 "FORGE_CACERT is not set: the forge is verified against the ailab CA only"),
                ("https://gitea-tls.gitea.svc.cluster.local:3443", None,
                 "FORGE_CACERT is not set: the forge is verified against the ailab CA only")):
            made = []
            env = {**base, "FORGE_URL": url, **({} if cacert is None else {"FORGE_CACERT": cacert})}
            with self.subTest(url=url, cacert=cacert), unittest.mock.patch.dict(os.environ, env, clear=True), \
                    unittest.mock.patch.object(signer, "Forge", lambda *a, **kw: made.append(a)), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                code = signer.main()
            self.assertEqual((code, made), (1, []))
            self.assertEqual(json.loads(out.getvalue())["refused"], [{"run": None, "why": why}])


if __name__ == "__main__":
    unittest.main()
