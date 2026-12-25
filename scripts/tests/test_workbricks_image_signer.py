"""Unit tests of the Workbricks image signer (ADR 0051): kubernetes/apps/infrastructure/workbricks-release/signer.py
and the CronJob that runs it.

A fake forge serves one consistent reviewed main merge and its release.yml run; each test breaks exactly one fact and
expects a refusal naming it. The vault, cosign and publish_image.py are faked at their call sites; the vault request
count they stand for was measured for real (signer.py, USES_PER_UNIT).
"""
import base64
import copy
import hashlib
import importlib.util
import json
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
RELEASE = ROOT / "kubernetes" / "apps" / "infrastructure" / "workbricks-release"
spec = importlib.util.spec_from_file_location("workbricks_image_signer", RELEASE / "signer.py")
signer = importlib.util.module_from_spec(spec)
sys.modules["workbricks_image_signer"] = signer
spec.loader.exec_module(signer)

SHA, HEAD, BASE, OLD = "a" * 40, "b" * 40, "c" * 40, "d" * 40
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


def world():
    """One consistent reviewed merge: main = SHA (merge of PR head HEAD onto BASE)."""
    wb = "/repos/cchifor/workbricks"
    return {
        "/user": {"login": signer.EXPECTED_FORGE_USER, "is_admin": False},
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

    def get(self, path):
        self.calls.append(path)
        key = path.split("?")[0]
        if key not in self.routes:
            raise signer.Refused(f"GET {key} answered 404")
        value = self.routes[key]
        if isinstance(value, list) and "page=" in path and int(re.search(r"page=(\d+)", path)[1]) > 1:
            value = []
        return value if isinstance(value, bytes) else (value if isinstance(value, str) else json.dumps(value)).encode()


def registry_ok(repo, digest):
    return digest


class Plan(unittest.TestCase):
    def plan(self, routes=None, registry=registry_ok):
        forge = FakeForge(routes or world())
        runs = signer.release_runs(forge)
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
        self.assertEqual([r["id"] for r, _ in signer.release_runs(FakeForge(w))], [RUN])
        w["/repos/cchifor/workbricks/actions/runs/9001/jobs"]["jobs"][0]["status"] = "in_progress"
        self.assertEqual(signer.release_runs(FakeForge(w)), [])
        w = world()
        jobs = w["/repos/cchifor/workbricks/actions/runs/9001/jobs"]["jobs"]
        jobs.append(dict(jobs[0], id=JOB + 2))
        self.assertEqual(signer.release_runs(FakeForge(w)), [], "two jobs named build: none is the build")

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

    def test_the_forge_credential_must_be_the_non_admin_reader(self):
        for me in ({"login": "dev-worker-2-bot", "is_admin": False}, {"login": signer.EXPECTED_FORGE_USER, "is_admin": True}):
            with self.subTest(me=me), self.assertRaises(signer.Refused):
                FakeForge({**world(), "/user": me})


class Signed(unittest.TestCase):
    REF = f"registry.chifor.me/workbricks/sandbox@{DIGESTS['sandbox']}"

    def run_fake(self, verify_rc=0, commit=SHA, kind=signer.LEGACY_SIGNATURE_TYPE, attest_rc=0):
        def run(argv, **kw):
            if argv[1] == "verify":
                out = [{"critical": {"type": kind, "image": {"docker-manifest-digest": DIGESTS["sandbox"]}},
                        "optional": {"commit": commit}}]
                return types.SimpleNamespace(returncode=verify_rc, stdout=json.dumps(out).encode())
            return types.SimpleNamespace(returncode=attest_rc, stdout=b"")
        return run

    def test_a_verifying_signature_and_attestation_for_the_commit_count(self):
        self.assertTrue(signer.signed("/tools/cosign", self.REF, SHA, ["k1", "k2"], run=self.run_fake()))

    def test_anything_less_is_unsigned(self):
        for kw in ({"verify_rc": 1}, {"commit": HEAD}, {"kind": "https://sigstore.dev/cosign/sign/v1"}, {"attest_rc": 1}):
            with self.subTest(kw=kw):
                self.assertFalse(signer.signed("/tools/cosign", self.REF, SHA, ["k1", "k2"], run=self.run_fake(**kw)))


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

    def test_the_pin_names_a_commit_and_both_files(self):
        self.assertRegex(signer.PIN["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(set(signer.PIN["files"]), {"scripts/publish_image.py", "scripts/guards/check_vulnerabilities.py"})
        for h in signer.PIN["files"].values():
            self.assertRegex(h, r"^[0-9a-f]{64}$")


class FakeVault(signer.Vault):
    def __init__(self, uses=13, keys=None):
        self.addr, self.token, self.calls, self.uses = "https://vault.invalid", "", [], uses
        self.keys = keys

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        if path == "auth/kubernetes/login":
            self.assertion = body
            return {"auth": {"client_token": "s.tok", "num_uses": self.uses}}
        if path.startswith("transit/keys/"):
            der = self.keys[path.rsplit("/", 1)[1]]
            pem = "-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(der).decode() + "\n-----END PUBLIC KEY-----\n"
            return {"data": {"keys": {"1": {"public_key": pem}}}}
        if path == "auth/token/revoke-self":
            return {}
        raise AssertionError(path)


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
        self.assertEqual(vault.calls[-1], ("POST", "auth/token/revoke-self"))
        self.assertEqual(vault.token, "")

    def test_a_short_use_cap_is_refused_before_anything_is_signed(self):
        vault = FakeVault(uses=12, keys=self.PINNED)
        out, calls = self.go(vault)
        self.assertIsInstance(out, signer.Refused)
        self.assertIn("this run needs 13", str(out))
        self.assertEqual(calls, [])
        self.assertEqual(vault.calls[-1], ("POST", "auth/token/revoke-self"))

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
    for name in ("signer-cronjob.yaml", "signer-network-policy.yaml", "secrets.yaml", "kustomization.yaml"):
        docs[name] = [d for d in yaml.safe_load_all((RELEASE / name).read_text()) if d]
    return docs


class Manifests(unittest.TestCase):
    docs = rendered()
    cron = docs["signer-cronjob.yaml"][0]
    pod = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]

    def test_the_cronjob_is_suspended_and_runs_one_job_at_a_time(self):
        s = self.cron["spec"]
        self.assertIs(s["suspend"], True)
        self.assertEqual((s["concurrencyPolicy"], s["jobTemplate"]["spec"]["backoffLimit"]), ("Forbid", 0))
        self.assertLess(s["jobTemplate"]["spec"]["activeDeadlineSeconds"], 600)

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

    def test_the_store_asks_only_for_c7s_audience(self):
        store = [d for d in self.docs["secrets.yaml"] if d["kind"] == "SecretStore"][0]
        ref = store["spec"]["provider"]["vault"]["auth"]["kubernetes"]
        self.assertEqual((ref["role"], ref["serviceAccountRef"]),
                         ("workbricks-release-secrets", {"name": "release-secrets", "audiences": ["openbao-workbricks-release-secrets"]}))

    def test_the_signer_mounts_what_it_reads(self):
        env = {e["name"]: e["value"] for e in self.pod["containers"][0]["env"]}
        mounts = [m["mountPath"] for m in self.pod["containers"][0]["volumeMounts"]]
        for var in ("FORGE_TOKEN_FILE", "REGISTRY_PASSWORD_FILE", "VAULT_CACERT", "VAULT_JWT_FILE", "COSIGN"):
            self.assertTrue(any(env[var].startswith(m + "/") for m in mounts), var)
        gen = self.docs["kustomization.yaml"][0]["configMapGenerator"][0]
        self.assertEqual(gen["namespace"], "workbricks-release")
        self.assertEqual(sorted(Path(f).name for f in gen["files"]), sorted(["signer.py", *signer.KEY_FILES.values()]))

    def test_every_copy_of_a_pinned_key_is_identical(self):
        for name in signer.KEY_FILES.values():
            ours = (RELEASE / "keys" / name).read_bytes()
            signer.pem_der(ours.decode())
            for other in ROOT.glob(f"docs/keys/{name}"):
                self.assertEqual(other.read_bytes(), ours, other)


if __name__ == "__main__":
    unittest.main()
