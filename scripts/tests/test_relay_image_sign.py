"""Unit tests of scripts/relay-image-sign.py's freeze checks (docs/runbooks/relay-image-signing.md).

A fake forge serves one consistent release; each test breaks exactly one fact and expects a refusal naming it. The
signing half (Transit, cosign, the registry) is exercised for real by test-relay-image-sign-e2e.sh.
"""
import base64
import copy
import hashlib
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
spec = importlib.util.spec_from_file_location("relay_image_sign", ROOT / "scripts" / "relay-image-sign.py")
ris = importlib.util.module_from_spec(spec)
sys.modules["relay_image_sign"] = ris
spec.loader.exec_module(ris)
dspec = importlib.util.spec_from_file_location("relay_image_sign_driver", ROOT / "scripts" / "relay-image-sign-driver.py")
drv = importlib.util.module_from_spec(dspec)
dspec.loader.exec_module(drv)

TAG = "v0.17.0"
LINE = "v0.17"
SHA = "a" * 40
HEAD = "b" * 40
BASE = "c" * 40
TAG_OBJ = "d" * 40
RUN = "170001"
DIGESTS = {
    "relay/worker-runtime": "sha256:" + "1" * 64,
    "relay/infrastructure-agent": "sha256:" + "2" * 64,
    "relay/egress-proxy": "sha256:" + "3" * 64,
}
# A v0.18 release: the same three, then the Pi worker runtime LAST.
TAG18 = "v0.18.0"
PI = "relay/worker-runtime-pi"
GUEST = "relay/vm-guest"  # the VM-per-agent provider's guest artifact, from v0.30
AGENT = "relay/vm-agent"  # the agent of a VM site, and its installer, from v0.31
INSTALLER = "relay/vm-agent-install"
DIGESTS18 = {**DIGESTS, PI: "sha256:" + "5" * 64}
TAG30 = "v0.30.0"
DIGESTS30 = {**DIGESTS18, GUEST: "sha256:" + "9" * 64}
TAG31 = "v0.31.0"
TAG32 = "v0.32.0"  # signs v0.31's seven
DIGESTS31 = {**DIGESTS18, AGENT: "sha256:" + "6" * 64, INSTALLER: "sha256:" + "7" * 64, GUEST: "sha256:" + "9" * 64}
# A well-formed tag whose line is never listed, so a new line only touches the dict, the docs row and the positive test.
UNLISTED = "v0.99.0"
ACTIVE_DER = bytes(range(91))
STANDBY_DER = bytes(range(1, 92))
TEST_DER = bytes(range(2, 93))


def pem_of(der: bytes) -> str:
    b = base64.b64encode(der).decode()
    return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(b[i:i + 64] for i in range(0, len(b), 64)) + "\n-----END PUBLIC KEY-----\n"


ACTIVE = pem_of(ACTIVE_DER)
STANDBY = pem_of(STANDBY_DER)
PINNED = {"active": ACTIVE, "standby": STANDBY}


def entry(name, role, der):
    return (f"    PinnedKey {{\n        name: \"{name}\",\n        role: KeyRole::{role},\n"
            f"        spki: \"{base64.b64encode(der).decode()}\",\n    }},\n")


def keys_rs(entries=None) -> str:
    """The layout the console owner described (bus 2629), with the cfg(test) TEST_KEY that must be ignored."""
    if entries is None:
        entries = [("relay-image-signing", "Active", ACTIVE_DER), ("relay-image-signing-standby", "Standby", STANDBY_DER)]
    return ("pub struct PinnedKey { pub name: &'static str, pub role: KeyRole, pub spki: &'static str }\n\n"
            "pub const PRODUCTION_KEYS: &[PinnedKey] = &[\n" + "".join(entry(*e) for e in entries) + "];\n\n"
            "#[cfg(any(test, feature = \"test-signing-key\"))]\n"
            "pub const TEST_KEY: PinnedKey = " + entry("relay-cluster-ci-test-2026-12", "Active", TEST_DER).strip().rstrip(",") + ";\n")


def asset_doc(release=None, digests=None, **over) -> dict:
    release, digests = release or TAG, DIGESTS if digests is None else digests
    doc = {"version": release, "sourceCommit": SHA, "runId": RUN,
           "image": "registry.chifor.me/relay/control-plane@sha256:" + "a" * 64,
           "tag": f"registry.chifor.me/relay/control-plane:{release}-{RUN}",
           "signedImages": [{"repo": r, "digest": d, "image": f"registry.chifor.me/{r}@{d}"} for r, d in digests.items()]}
    doc.update(over)
    return doc


def review(rid, uid, state, commit, at, **kw):
    return {"id": rid, "user": {"id": uid, "login": ris.BOTS.get(uid, "someone")}, "state": state,
            "commit_id": commit, "submitted_at": at, "dismissed": kw.get("dismissed", False), "stale": kw.get("stale", False)}


def job_log(lines) -> bytes:
    return "\n".join(f"2026-12-05T10:00:00.0000000Z {l}" for l in lines).encode()


class FakeForge(ris.Forge):
    def __init__(self, tag=TAG, digests=None):  # no network, no identity check
        digests = DIGESTS if digests is None else digests
        line = tag.rsplit(".", 1)[0]
        self.tag, self.digests = tag, digests
        self.api_map = {
            f"/repos/{ris.RELAY}/git/refs/tags/{tag}": [
                {"ref": f"refs/tags/{tag}", "object": {"type": "tag", "sha": TAG_OBJ}},
                {"ref": f"refs/tags/{tag}-rc1", "object": {"type": "tag", "sha": "e" * 40}}],
            f"/repos/{ris.RELAY}/git/tags/{TAG_OBJ}": {"tag": tag, "object": {"type": "commit", "sha": SHA}},
            f"/repos/{ris.RELAY}/git/commits/{SHA}?stat=false&verification=false&files=false": {
                "sha": SHA, "parents": [{"sha": BASE}, {"sha": HEAD}],
                "commit": {"message": f"Merge pull request 'release: {tag}' (#800) from prepare/{tag} into release/{line}\n\nbody"}},
            f"/repos/{ris.RELAY}/pulls/800": {"number": 800, "merged": True, "merge_commit_sha": SHA,
                                              "base": {"ref": f"release/{line}"}, "head": {"sha": HEAD},
                                              "merged_by": {"id": 48, "login": "reviewer-codex"}},
            f"/repos/{ris.RELAY}/branches/release%2F{line}": {"name": f"release/{line}", "protected": True},
            f"/repos/{ris.RELAY}/pulls/800/reviews?limit=50&page=1": [
                review(1, 47, "REQUEST_CHANGES", BASE, "2026-12-05T09:00:00Z"),
                review(2, 47, "APPROVED", HEAD, "2026-12-05T09:30:00Z"),
                review(3, 48, "APPROVED", HEAD, "2026-12-05T09:31:00Z"),
                review(4, 99, "APPROVED", "f" * 40, "2026-12-05T09:40:00Z")],
            f"/repos/{ris.RELAY}/releases/tags/{tag}": {"tag_name": tag, "draft": False, "assets": [
                {"name": "SHA256SUMS", "uuid": "0" * 8 + "-0000-0000-0000-" + "0" * 12, "size": 10},
                {"name": f"deployment-images-{RUN}.json", "uuid": "11111111-2222-3333-4444-555555555555", "size": None}]},
            f"/repos/{ris.RELAY}/actions/runs/{RUN}": {"event": "push", "status": "completed", "conclusion": "success",
                                                      "head_sha": SHA, "path": f"release.yaml@refs/tags/{tag}"},
            f"/repos/{ris.RELAY}/actions/runs/{RUN}/jobs": {"jobs": [
                {"id": 9001, "name": "release", "conclusion": "success"},
                {"id": 9002, "name": "images", "conclusion": "success"}]},
        }
        self.get_map = {
            f"{ris.API}/repos/{ris.RELAY}/actions/jobs/9001/logs": job_log(["building the control-plane image"]),
            f"{ris.API}/repos/{ris.RELAY}/actions/jobs/9002/logs": job_log([f"IMAGE {r} {d}" for r, d in digests.items()]),
            f"{ris.API}/repos/{ris.RELAY}/raw/{ris.KEYS_PATH}?ref={SHA}": keys_rs().encode(),
        }
        self.set_asset(asset_doc(tag, digests))

    def set_asset(self, doc, size_delta=0):
        self.asset = json.dumps(doc).encode()
        self.api_map[f"/repos/{ris.RELAY}/releases/tags/{self.tag}"]["assets"][1]["size"] = len(self.asset) + size_delta

    def api(self, path):
        if path not in self.api_map:
            raise ris.Refused(f"GET {path} answered 404")
        return copy.deepcopy(self.api_map[path])

    def get(self, url):
        if url not in self.get_map:
            raise ris.Refused(f"GET {url} answered 404")
        return self.get_map[url]

    def attachment(self, uuid):
        assert uuid == "11111111-2222-3333-4444-555555555555", uuid
        return self.asset


def registry_ok(repo, digest):
    return digest


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.f = FakeForge()
        self.pinned = {k: ris.normalise_pem(v) for k, v in PINNED.items()}

    def plan(self, registry=registry_ok):
        return ris.build_plan(self.f, TAG, self.pinned, registry_check=registry)

    def refused(self, fragment, registry=registry_ok):
        with self.assertRaises(ris.Refused) as cm:
            self.plan(registry)
        self.assertIn(fragment, str(cm.exception))

    def test_a_consistent_release_freezes_into_a_plan(self):
        p = self.plan()
        self.assertEqual((p["tag"], p["tagObject"], p["commit"], p["branch"]), (TAG, TAG_OBJ, SHA, f"release/{LINE}"))
        self.assertEqual((p["releasePr"], p["releasePrHead"], p["run"]), (800, HEAD, int(RUN)))
        self.assertEqual(p["approvals"], {"reviewer-claude": 2, "reviewer-codex": 3})
        self.assertEqual(p["images"], [{"repo": r, "digest": DIGESTS[r]} for r in ris.SIGNED_REPOS_BY_LINE[(0, 17)]])
        self.assertEqual([i["repo"] for i in p["images"]], list(DIGESTS))
        self.assertEqual(p["asset"]["sha256"], hashlib.sha256(self.f.asset).hexdigest())
        self.assertTrue(p["keys"]["active"].startswith("sha256:"))

    # 1. the tag
    def test_lightweight_tag_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/git/refs/tags/{TAG}"][0]["object"]["type"] = "commit"
        self.refused("lightweight tag")

    def test_tag_object_for_another_tag_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/git/tags/{TAG_OBJ}"]["tag"] = "v0.15.9"
        self.refused("does not name a commit")

    def test_malformed_tag_refused(self):
        with self.assertRaises(ris.Refused):
            ris.build_plan(self.f, "v0.16", self.pinned, registry_check=registry_ok)

    # 2. the release PR
    def test_non_merge_commit_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/git/commits/{SHA}?stat=false&verification=false&files=false"]["parents"] = [{"sha": BASE}]
        self.refused("not a merge commit")

    def test_merge_into_another_branch_refused(self):
        c = self.f.api_map[f"/repos/{ris.RELAY}/git/commits/{SHA}?stat=false&verification=false&files=false"]
        c["commit"]["message"] = f"Merge pull request 'x' (#800) from prepare/{TAG} into main"
        self.refused(f"is not a PR merge into release/{LINE}")

    def test_pr_merged_as_another_commit_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/pulls/800"]["merge_commit_sha"] = "e" * 40
        self.refused("did not merge as")

    def test_head_not_second_parent_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/pulls/800"]["head"]["sha"] = "e" * 40
        self.refused("second parent")

    def test_merged_by_anyone_else_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/pulls/800"]["merged_by"] = {"id": 77, "login": "dev-worker-4-bot"}
        self.refused("not merged by a review bot or the owner")

    def test_owner_merge_accepted_with_both_bot_approvals_and_recorded(self):
        # A release PR that changes keys.rs (a protected file) can only be owner-merged; the bots still approve it.
        self.f.api_map[f"/repos/{ris.RELAY}/pulls/800"]["merged_by"] = {"id": 3, "login": "chifor"}
        self.assertEqual(self.plan()["mergedBy"], "chifor")
        self.f.api_map[f"/repos/{ris.RELAY}/pulls/800/reviews?limit=50&page=1"][2]["commit_id"] = BASE
        self.refused("reviewer-codex approved")

    def test_malformed_asset_refused_not_a_traceback(self):
        for raw in (b"\xff\xfe not utf-8", b"not json", b"[1, 2]"):
            self.f.asset = raw
            self.f.api_map[f"/repos/{ris.RELAY}/releases/tags/{TAG}"]["assets"][1]["size"] = len(raw)
            with self.assertRaises(ris.Refused):
                self.plan()

    def test_unprotected_release_branch_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/branches/release%2F{LINE}"]["protected"] = False
        self.refused("is not a protected branch")

    def test_bot_approval_of_an_older_head_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/pulls/800/reviews?limit=50&page=1"][2]["commit_id"] = BASE
        self.refused("reviewer-codex approved")

    def test_bot_whose_last_verdict_requests_changes_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/pulls/800/reviews?limit=50&page=1"].append(
            review(5, 47, "REQUEST_CHANGES", HEAD, "2026-12-05T09:50:00Z"))
        self.refused("reviewer-claude's last verdict is REQUEST_CHANGES")

    def test_dismissed_approval_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/pulls/800/reviews?limit=50&page=1"][1]["dismissed"] = True
        self.refused("dismissed or stale")

    def test_same_login_other_account_does_not_count(self):
        reviews = self.f.api_map[f"/repos/{ris.RELAY}/pulls/800/reviews?limit=50&page=1"]
        reviews[2]["user"] = {"id": 4848, "login": "reviewer-codex"}
        self.refused("reviewer-codex (id 48) never gave a verdict")

    # 3. the asset
    def test_two_assets_refused(self):
        rel = self.f.api_map[f"/repos/{ris.RELAY}/releases/tags/{TAG}"]
        rel["assets"].append({"name": "deployment-images-170002.json", "uuid": "x", "size": 1})
        self.refused("not exactly one")

    def test_draft_release_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/releases/tags/{TAG}"]["draft"] = True
        self.refused("no published release")

    def test_size_mismatch_refused(self):
        self.f.set_asset(asset_doc(), size_delta=1)
        self.refused("size differs")

    def test_asset_for_another_version_or_commit_refused(self):
        self.f.set_asset(asset_doc(version="v0.17.1"))
        self.refused("version is not the tag")
        self.f.set_asset(asset_doc(sourceCommit="e" * 40))
        self.refused("sourceCommit is not the tagged commit")
        self.f.set_asset(asset_doc(runId="170002"))
        self.refused("runId is not its file name's")

    def test_release_without_signed_images_refused(self):
        doc = asset_doc()
        del doc["signedImages"]
        self.f.set_asset(doc)
        self.refused("no signedImages list")

    def test_extra_missing_duplicate_or_reordered_repository_refused(self):
        for mutate in (lambda l: l.append({"repo": "relay/control-plane", "digest": "sha256:" + "4" * 64,
                                           "image": "registry.chifor.me/relay/control-plane@sha256:" + "4" * 64}),
                       lambda l: l.pop(),
                       lambda l: l.append(dict(l[0])),
                       lambda l: l.reverse()):
            doc = asset_doc()
            mutate(doc["signedImages"])
            self.f.set_asset(doc)
            self.refused("in that order")

    def test_malformed_digest_or_image_refused(self):
        doc = asset_doc()
        doc["signedImages"][0]["digest"] = "sha256:ABC"
        doc["signedImages"][0]["image"] = "registry.chifor.me/relay/worker-runtime@sha256:ABC"
        self.f.set_asset(doc)
        self.refused("is not sha256:<64 hex>")
        doc = asset_doc()
        doc["signedImages"][1]["image"] = "registry.example.com/relay/infrastructure-agent@" + DIGESTS["relay/infrastructure-agent"]
        self.f.set_asset(doc)
        self.refused("image is not registry.chifor.me/<repo>@<digest>")
        doc = asset_doc()
        doc["signedImages"][2]["extra"] = 1
        self.f.set_asset(doc)
        self.refused("is not {repo, digest, image}")

    def test_top_level_control_plane_image_is_ignored(self):
        self.f.set_asset(asset_doc(image="anything", tag="anything"))
        self.assertEqual(self.plan()["images"], [{"repo": r, "digest": DIGESTS[r]} for r in ris.SIGNED_REPOS_BY_LINE[(0, 17)]])

    def test_a_v017_asset_listing_the_pi_image_is_refused(self):
        # v0.17's set is exactly three: the v0.18 addition must not be signable under a v0.17 tag.
        self.f.set_asset(asset_doc(digests=DIGESTS18))
        self.refused("in that order")

    # 4. provenance
    def test_dispatch_run_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/actions/runs/{RUN}"]["event"] = "workflow_dispatch"
        self.refused("not triggered by a push")

    def test_run_of_another_workflow_or_ref_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/actions/runs/{RUN}"]["path"] = "worker-images.yaml@refs/heads/main"
        self.refused("is not release.yaml on the tag push")

    def test_run_at_another_commit_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/actions/runs/{RUN}"]["head_sha"] = HEAD
        self.refused("did not run at")

    def test_failed_job_refused(self):
        self.f.api_map[f"/repos/{ris.RELAY}/actions/runs/{RUN}/jobs"]["jobs"][1]["conclusion"] = "failure"
        self.refused("did not succeed")

    def test_image_lines_must_be_exactly_one_per_signed_image(self):
        url = f"{ris.API}/repos/{ris.RELAY}/actions/jobs/9002/logs"
        good = [f"IMAGE {r} {d}" for r, d in DIGESTS.items()]
        for lines in (good[:2],                                                     # one missing
                      good + ["IMAGE relay/worker-runtime sha256:" + "8" * 64],     # a second digest
                      good + [good[0]],                                             # a repeated line
                      good + ["IMAGE relay/control-plane sha256:" + "9" * 64]):     # another image
            self.f.get_map[url] = job_log(lines)
            self.refused("not exactly one per signed image")

    # 5. the key list
    def test_keys_rs_mismatches_refused(self):
        url = f"{ris.API}/repos/{ris.RELAY}/raw/{ris.KEYS_PATH}?ref={SHA}"
        a = ("relay-image-signing", "Active", ACTIVE_DER)
        b = ("relay-image-signing-standby", "Standby", STANDBY_DER)
        cases = [([a], "exactly two"),
                 ([a, b, ("extra", "Standby", TEST_DER)], "exactly two"),
                 ([b, a], "is not [relay-image-signing Active"),
                 ([a, ("relay-image-signing-standby", "Active", STANDBY_DER)], "is not [relay-image-signing Active"),
                 ([a, ("relay-image-signing-standby", "Standby", TEST_DER)], "does not pin exactly")]
        for entries, fragment in cases:
            self.f.get_map[url] = keys_rs(entries).encode()
            self.refused(fragment)
        self.f.get_map[url] = b"pub const OTHER: u8 = 1;\n"
        self.refused("no PRODUCTION_KEYS array")

    # 6. the registry
    def test_digest_missing_from_registry_refused(self):
        def missing(repo, digest):
            raise ris.Refused(f"{repo}@{digest} is not in the registry (404)")
        self.refused("is not in the registry", registry=missing)


class FormatTest(unittest.TestCase):
    def test_image_lines_ignore_lookalikes(self):
        text = "\n".join([
            "2026-12-05T10:00:00Z IMAGE relay/worker-runtime sha256:" + "1" * 64,
            "2026-12-05T10:00:01Z echo IMAGE relay/worker-runtime sha256:" + "2" * 64,
            "2026-12-05T10:00:02Z IMAGE relay/worker-runtime sha256:" + "3" * 63,
        ])
        self.assertEqual(ris.image_lines(text), [("relay/worker-runtime", "sha256:" + "1" * 64)])

    def test_parse_keys_reads_production_keys_and_ignores_test_key(self):
        self.assertEqual(ris.parse_keys(keys_rs()), {"active": ACTIVE_DER, "standby": STANDBY_DER})

    def test_ailab_pins_match_the_console_owners_keys_rs(self):
        # bus 2629: the exact PRODUCTION_KEYS spki values Relay committed; ailab's docs/keys must be the same DER.
        relay = {"active": "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEes6oYD1E4Fo1o+kBMdBLhSQaTE+lRaM7O+qpnOjoVdqSu36gcXkjydbWCwf1gQc+gFYEC51O5Xf4PTwUFXs3pw==",
                 "standby": "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAElX6G6rgYQS54Q9s6RMsmxLtG8x3TOg1niF/QDksDJZuTSYBv5zaCFA6XbL/CRywzVyfYrFUM9fNJI1Uo0AGogA=="}
        pinned = ris.load_pinned_keys()
        for slot, spki in relay.items():
            self.assertEqual(ris.pem_der(pinned[slot]), base64.b64decode(spki), slot)
        self.assertEqual(ris.pem_fingerprint(pinned["active"]),
                         "sha256:0f4fd9b62541a89015804577952b89a0d4f74b86a9920275f9a4fe1d6d06df9c")
        self.assertEqual(ris.pem_fingerprint(pinned["standby"]),
                         "sha256:10699fa5985bcba3e014a68cdb05a3038ef2486cc13f4b32ba9edb8cb9de6795")

    def test_fingerprint_is_of_the_der(self):
        body = "".join(ris.normalise_pem(ACTIVE).splitlines()[1:-1])
        self.assertEqual(ris.pem_fingerprint(ACTIVE), "sha256:" + hashlib.sha256(base64.b64decode(body)).hexdigest())

    def test_pinned_key_files_are_public_keys_when_present(self):
        for slot, path in ris.PINNED_KEYS.items():
            if path.exists():
                self.assertIn("-----BEGIN PUBLIC KEY-----", path.read_text(encoding="utf-8"), slot)
                self.assertNotIn("PRIVATE", path.read_text(encoding="utf-8"), slot)


class TokenLifecycleTest(unittest.TestCase):
    """The per-run token: a rejected token is revoked by accessor before the refusal propagates (review 32284), and
    execute() revokes the accepted one whatever happens after the mint."""

    def setUp(self):
        self.calls = []
        self.lookup = {"policies": [ris.TOKEN_ROLE], "orphan": True, "renewable": False, "ttl": 899}
        self.saved = (ris.openbao_call, ris.breakglass_token)

        def fake_call(method, path, token, body=None, ip=""):
            self.calls.append((path, token))
            if path.startswith("auth/token/create/"):
                return {"auth": {"client_token": "s.signer", "accessor": "acc-1"}}
            if path == "auth/token/lookup-accessor":
                if self.lookup is None:
                    raise ris.Refused("OpenBao POST auth/token/lookup-accessor answered 500")
                return {"data": dict(self.lookup)}
            if path in ("auth/token/revoke-accessor", "auth/token/revoke-self"):
                return {}
            raise AssertionError(path)

        ris.openbao_call = fake_call
        ris.breakglass_token = lambda: "s.admin"

    def tearDown(self):
        ris.openbao_call, ris.breakglass_token = self.saved

    def revoked(self):
        return [c for c in self.calls if c[0] == "auth/token/revoke-accessor"]

    def test_an_accepted_token_is_returned_and_not_revoked(self):
        self.assertEqual(ris.mint_signing_token("192.0.2.1"), ("s.signer", "acc-1"))
        self.assertEqual(self.revoked(), [])

    def test_a_token_with_the_wrong_shape_is_revoked_then_refused(self):
        for bad in ({"policies": [ris.TOKEN_ROLE, "default"]}, {"orphan": False}, {"renewable": True}, {"ttl": 3600}):
            self.calls.clear()
            self.lookup = {"policies": [ris.TOKEN_ROLE], "orphan": True, "renewable": False, "ttl": 899, **bad}
            with self.assertRaises(ris.Refused):
                ris.mint_signing_token("192.0.2.1")
            self.assertEqual(self.revoked(), [("auth/token/revoke-accessor", "s.admin")], bad)

    def test_a_failed_lookup_still_revokes(self):
        self.lookup = None
        with self.assertRaises(ris.Refused):
            ris.mint_signing_token("192.0.2.1")
        self.assertEqual(self.revoked(), [("auth/token/revoke-accessor", "s.admin")])

    def test_execute_revokes_the_token_when_a_later_step_fails(self):
        saved = (ris.ensure_signer_image, ris.openbao_ip, ris.vault_public_keys)
        ris.ensure_signer_image = lambda: None
        ris.openbao_ip = lambda: "192.0.2.1"

        def bad_keys(token, ip):
            raise ris.Refused("transit key relay-image-signing has the wrong settings")

        ris.vault_public_keys = bad_keys
        try:
            with self.assertRaises(ris.Refused):
                ris.execute({"tag": TAG, "commit": SHA, "images": []}, {k: ris.normalise_pem(v) for k, v in PINNED.items()})
        finally:
            ris.ensure_signer_image, ris.openbao_ip, ris.vault_public_keys = saved
        self.assertIn(("auth/token/revoke-self", "s.signer"), self.calls)


class DriverRequestTest(unittest.TestCase):
    """The driver's own input checks (it runs them before any cosign call)."""

    def good(self):
        return {"vaultToken": "t", "registry": "registry.chifor.me", "registryUser": "relay-signer",
                "registryPassword": "p", "version": TAG, "commit": SHA,
                "images": [{"repo": r, "digest": d} for r, d in DIGESTS.items()],
                "keys": dict(PINNED)}

    def refused(self, req, fragment):
        with self.assertRaises(SystemExit):
            from contextlib import redirect_stdout
            import io
            buf = io.StringIO()
            with redirect_stdout(buf):
                try:
                    drv.load_request(json.dumps(req))
                finally:
                    self.assertIn(fragment, buf.getvalue())

    def test_good_request_loads(self):
        self.assertEqual(drv.load_request(json.dumps(self.good()))["version"], TAG)

    def test_bad_requests_refused(self):
        r = self.good(); r["images"][0]["repo"] = "relay/relay"
        self.refused(r, "exactly the signed repositories")
        r = self.good(); r["images"].append({"repo": PI, "digest": DIGESTS18[PI]})
        self.refused(r, "exactly the signed repositories")         # v0.17 naming the v0.18 image
        r = self.good(); r["images"].reverse()
        self.refused(r, "in order")
        r = self.good(); r["images"].append("relay/egress-proxy")
        self.refused(r, "exactly the signed repositories")         # a malformed entry is not filtered out
        r = self.good(); r["version"] = UNLISTED
        self.refused(r, "has no signed image set")
        r = self.good(); r["version"] = "v0.16.3"
        self.refused(r, "has no signed image set")
        r = self.good(); r["version"] = "v0.017.0"
        self.refused(r, "malformed")
        r = self.good(); r["images"][0]["digest"] = "sha256:abc"
        self.refused(r, "bad digest")
        r = self.good(); r["version"] = "main"
        self.refused(r, "malformed")
        r = self.good(); r["keys"]["third"] = ACTIVE
        self.refused(r, "exactly active and standby")
        r = self.good(); del r["vaultToken"]
        self.refused(r, "missing vaultToken")

    def test_sign_flags_pin_the_legacy_format_and_no_tlog(self):
        self.assertEqual(drv.FORMAT_FLAGS, ["--new-bundle-format=false", "--use-signing-config=false", "--tlog-upload=false"])
        self.assertEqual(drv.ACTIVE_KMS, "hashivault://relay-image-signing")

    def test_a_v018_request_needs_all_four_with_pi_last(self):
        r = self.good(); r["version"] = TAG18
        r["images"] = [{"repo": k, "digest": d} for k, d in DIGESTS18.items()]
        self.assertEqual([i["repo"] for i in drv.load_request(json.dumps(r))["images"]][-1], PI)
        r = self.good(); r["version"] = TAG18                       # the three alone
        self.refused(r, "exactly the signed repositories")
        r = self.good(); r["version"] = TAG18
        r["images"] = [{"repo": PI, "digest": DIGESTS18[PI]}] + [{"repo": k, "digest": d} for k, d in DIGESTS.items()]
        self.refused(r, "in order")                                 # pi first

    def test_a_v030_request_needs_all_five_with_the_guest_artifact_last(self):
        r = self.good(); r["version"] = TAG30
        r["images"] = [{"repo": k, "digest": d} for k, d in DIGESTS30.items()]
        self.assertEqual([i["repo"] for i in drv.load_request(json.dumps(r))["images"]], [*DIGESTS18, GUEST])
        r["images"] = [{"repo": k, "digest": d} for k, d in DIGESTS18.items()]
        self.refused(r, "exactly the signed repositories")
        r["images"] = [{"repo": k, "digest": DIGESTS30[k]} for k in (GUEST, *DIGESTS18)]
        self.refused(r, "in order")

    def test_a_v031_request_needs_all_seven_in_order(self):
        r = self.good(); r["version"] = TAG31
        r["images"] = [{"repo": k, "digest": d} for k, d in DIGESTS31.items()]
        self.assertEqual([i["repo"] for i in drv.load_request(json.dumps(r))["images"]], [*DIGESTS18, AGENT, INSTALLER, GUEST])
        for left_out in (AGENT, INSTALLER, GUEST):
            r["images"] = [{"repo": k, "digest": d} for k, d in DIGESTS31.items() if k != left_out]
            self.refused(r, "exactly the signed repositories")
        r["images"] = [{"repo": k, "digest": d} for k, d in DIGESTS30.items()]     # v0.30's five
        self.refused(r, "exactly the signed repositories")
        r["images"] = [{"repo": k, "digest": DIGESTS31[k]} for k in (*DIGESTS18, INSTALLER, AGENT, GUEST)]
        self.refused(r, "in order")

    def run_driver(self, version, digests):
        """The driver's whole main() with this request on stdin: its exit code, its result line and every cosign call
        (stubbed: no image has a signature until `cosign sign` ran for it)."""
        import io
        from contextlib import redirect_stdout
        r = self.good(); r["version"] = version
        r["images"] = [{"repo": k, "digest": d} for k, d in digests.items()]
        calls, saved, out = [], (drv.setup, drv.run_cosign, sys.stdin), io.StringIO()

        def cosign(args, docker_config, token=""):
            ref = args[-1]
            digest, signed = ref.partition("@")[2], ["sign", ref] in calls
            calls.append([args[0], ref])
            ann = dict(a.split("=", 1) for f, a in zip(args, args[1:]) if f == "-a")
            seen = [{"critical": {"image": {"docker-manifest-digest": digest}}, "optional": ann}]
            return drv.subprocess.CompletedProcess(args, 0 if args[0] == "sign" or signed else 1, json.dumps(seen), "")
        drv.setup = lambda req: {"push": "push", "anon": "anon", "keys": "keys"}
        drv.run_cosign, sys.stdin = cosign, io.StringIO(json.dumps(r))
        try:
            with redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                drv.main()
        finally:
            drv.setup, drv.run_cosign, sys.stdin = saved
        return cm.exception.code, json.loads(out.getvalue()), calls

    def test_a_v030_run_that_is_offered_the_vm_agent_images_signs_nothing(self):
        def signed(calls):
            return [ref.partition("/")[2].partition("@")[0] for verb, ref in calls if verb == "sign"]
        # The same seven are signed under v0.31 and the five under v0.30, so the refusals below are the line's.
        for version, digests in ((TAG31, DIGESTS31), (TAG30, DIGESTS30)):
            code, result, calls = self.run_driver(version, digests)
            self.assertEqual((code, result["ok"], signed(calls)), (0, True, list(digests)), version)
        both_last = {**DIGESTS30, AGENT: DIGESTS31[AGENT], INSTALLER: DIGESTS31[INSTALLER]}
        one = [{k: v for k, v in DIGESTS31.items() if k != repo} for repo in (AGENT, INSTALLER)]
        for version in (TAG30, "v0.30.1"):
            for digests in (DIGESTS31, both_last, *one):
                code, result, calls = self.run_driver(version, digests)
                self.assertEqual((code, calls), (1, []), list(digests))
                self.assertEqual(result, {"ok": False, "error": f"images must name exactly the signed repositories of {version}'s line, in order"})

    def test_driver_and_signer_agree_on_the_repositories(self):
        self.assertEqual(drv.REPOS_BY_LINE, ris.SIGNED_REPOS_BY_LINE)


class ReleaseLineTest(unittest.TestCase):
    """SIGNED_REPOS_BY_LINE: each listed line's exact set; an unlisted line is refused, never inherited."""

    def test_each_line_signs_its_own_set(self):
        three = ("relay/worker-runtime", "relay/infrastructure-agent", "relay/egress-proxy")
        for tag in ("v0.17.0", "v0.17.1", "v0.17.12"):
            self.assertEqual(ris.signed_repos(tag), three, tag)
        for tag in ("v0.18.0", "v0.18.7"):
            self.assertEqual(ris.signed_repos(tag), three + (PI,), tag)
        for tag in ("v0.19.0", "v0.19.3", "v0.20.0", "v0.20.4", "v0.21.0", "v0.21.3", "v0.22.0", "v0.22.1", "v0.23.0", "v0.23.1",
                    "v0.24.0", "v0.24.1", "v0.25.0", "v0.25.1", "v0.26.0", "v0.26.1", "v0.27.0", "v0.27.1", "v0.28.0", "v0.28.1",
                    "v0.29.0", "v0.29.1"):
            self.assertEqual(ris.signed_repos(tag), three + (PI,), tag)
        for tag in ("v0.30.0", "v0.30.1"):
            self.assertEqual(ris.signed_repos(tag), three + (PI, GUEST), tag)
        for tag in ("v0.31.0", "v0.31.1", "v0.32.0", "v0.32.1"):
            self.assertEqual(ris.signed_repos(tag), three + (PI, AGENT, INSTALLER, GUEST), tag)

    def test_unlisted_lines_are_refused(self):
        for tag in ("v0.16.0", UNLISTED, "v1.0.0", "v0.170.0", "v0.190.0", "v0.200.0", "v0.210.0", "v0.220.0", "v0.230.0",
                    "v0.240.0", "v0.250.0", "v0.260.0", "v0.270.0", "v0.280.0", "v0.290.0", "v0.300.0", "v0.310.0",
                    "v0.320.0"):
            with self.assertRaises(ris.Refused) as cm:
                ris.signed_repos(tag)
            self.assertIn("has no signed image set", str(cm.exception), tag)

    def test_leading_zeros_are_not_a_listed_line(self):
        for tag in ("v0.017.0", "v00.17.0", "v0.17.01", "v0.018.0", "v0.019.0", "v0.020.0", "v0.021.0", "v0.022.0", "v0.023.0",
                    "v0.024.0", "v0.025.0", "v0.026.0", "v0.027.0", "v0.028.0", "v0.029.0", "v0.030.0", "v0.031.0",
                    "v0.032.0"):
            with self.assertRaises(ris.Refused) as cm:
                ris.signed_repos(tag)
            self.assertIn("is not a release tag", str(cm.exception), tag)
            self.assertIsNone(drv.TAG_RE.fullmatch(tag), tag)

    def test_build_plan_refuses_an_unlisted_line_before_any_forge_call(self):
        class NoForge(ris.Forge):
            def __init__(self):
                pass

            def api(self, path):
                raise AssertionError(f"forge called: {path}")

            def get(self, url):
                raise AssertionError(f"forge called: {url}")
        with self.assertRaises(ris.Refused) as cm:
            ris.build_plan(NoForge(), UNLISTED, {}, registry_check=registry_ok)
        self.assertIn("has no signed image set", str(cm.exception))

    def test_the_cli_refuses_an_unlisted_line_before_any_credential(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        saved = (ris.Forge.from_git_credentials, ris.load_pinned_keys)

        def boom(*a, **k):
            raise AssertionError("a credential or key was read for an unlisted line")
        ris.Forge.from_git_credentials = staticmethod(boom)
        ris.load_pinned_keys = boom
        err = io.StringIO()
        try:
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                rc = ris.main(["sign", UNLISTED, "--execute"])
        finally:
            ris.Forge.from_git_credentials, ris.load_pinned_keys = saved
        self.assertEqual(rc, 1)
        self.assertIn("REFUSED: release line v0.99 has no signed image set", err.getvalue())


class HostToDriverTest(unittest.TestCase):
    """execute(): the request the host hands the signer container is exactly the plan's images, in the plan's order,
    and the driver's own load_request() accepts it, for each line. Every external call is stubbed; the container's
    stdin is captured instead of run."""

    def request_for(self, tag, digests):
        f = FakeForge(tag, digests)
        pinned = {k: ris.normalise_pem(v) for k, v in PINNED.items()}
        plan = ris.build_plan(f, tag, pinned, registry_check=registry_ok)
        captured = {}
        names = ("ensure_signer_image", "openbao_ip", "mint_signing_token", "vault_public_keys", "registry_password",
                 "run_signer", "openbao_call")
        saved = {n: getattr(ris, n) for n in names}
        ris.ensure_signer_image = lambda: None
        ris.openbao_ip = lambda: "192.0.2.1"
        ris.mint_signing_token = lambda ip: ("s.signer", "acc-1")
        ris.vault_public_keys = lambda token, ip: dict(pinned)
        ris.registry_password = lambda: "p"
        ris.openbao_call = lambda *a, **k: {}

        class Captured(Exception):
            pass

        def run_signer(request, ip):   # capture what would go to the container's stdin, then stop the run there
            captured["request"] = json.loads(json.dumps(request))
            raise Captured()
        ris.run_signer = run_signer
        try:
            with self.assertRaises(Captured):
                ris.execute(plan, pinned)
        finally:
            for n, v in saved.items():
                setattr(ris, n, v)
        return plan, captured["request"]

    def test_each_line_s_request_is_the_plan_s_images_and_the_driver_accepts_it(self):
        for tag, digests in ((TAG, DIGESTS), (TAG18, DIGESTS18), (TAG30, DIGESTS30), (TAG31, DIGESTS31), (TAG32, DIGESTS31)):
            plan, req = self.request_for(tag, digests)
            self.assertEqual(req["images"], plan["images"], tag)
            self.assertEqual([i["repo"] for i in req["images"]], list(digests), tag)
            self.assertEqual(req["version"], tag)
            loaded = drv.load_request(json.dumps(req))
            self.assertEqual([i["repo"] for i in loaded["images"]], list(ris.signed_repos(tag)), tag)


class PlanV018Test(unittest.TestCase):
    """A v0.18 release: four images, relay/worker-runtime-pi LAST; every per-image check covers the Pi image too."""

    def setUp(self):
        self.f = FakeForge(TAG18, DIGESTS18)
        self.pinned = {k: ris.normalise_pem(v) for k, v in PINNED.items()}

    def plan(self, registry=registry_ok):
        return ris.build_plan(self.f, TAG18, self.pinned, registry_check=registry)

    def refused(self, fragment, registry=registry_ok):
        with self.assertRaises(ris.Refused) as cm:
            self.plan(registry)
        self.assertIn(fragment, str(cm.exception))

    def test_a_v018_release_freezes_four_images_pi_last(self):
        p = self.plan()
        self.assertEqual(p["branch"], "release/v0.18")
        self.assertEqual(p["images"], [{"repo": r, "digest": d} for r, d in DIGESTS18.items()])
        self.assertEqual(p["images"][-1]["repo"], PI)

    def test_a_v018_asset_without_pi_or_with_pi_elsewhere_is_refused(self):
        self.f.set_asset(asset_doc(TAG18, DIGESTS))
        self.refused("in that order")
        doc = asset_doc(TAG18, DIGESTS18)
        doc["signedImages"].insert(0, doc["signedImages"].pop())
        self.f.set_asset(doc)
        self.refused("in that order")

    def test_pi_provenance_must_be_exactly_one_line_with_its_digest(self):
        url = f"{ris.API}/repos/{ris.RELAY}/actions/jobs/9002/logs"
        good = [f"IMAGE {r} {d}" for r, d in DIGESTS18.items()]
        for lines in (good[:-1],                                    # pi missing
                      good + [good[-1]],                            # pi twice
                      good[:-1] + [f"IMAGE {PI} sha256:" + "6" * 64],   # pi with another digest
                      good + [f"IMAGE {PI} sha256:" + "6" * 64]):   # a second pi digest
            self.f.get_map[url] = job_log(lines)
            self.refused("not exactly one per signed image")

    def test_pi_missing_from_the_registry_is_refused(self):
        def no_pi(repo, digest):
            if repo == PI:
                raise ris.Refused(f"{repo}@{digest} is not in the registry (404)")
            return digest
        self.refused(f"{PI}@", registry=no_pi)


class LinePlanTest(unittest.TestCase):
    """What the plan tests of one line share: a release of TAG_ with DIGESTS_, and one thing changed in it."""
    TAG_, DIGESTS_ = TAG, DIGESTS

    def plan(self, digests=None, logged=None, registry=registry_ok):
        forge = FakeForge(self.TAG_, self.DIGESTS_)
        forge.set_asset(asset_doc(self.TAG_, self.DIGESTS_ if digests is None else digests))
        if logged is not None:
            forge.get_map[f"{ris.API}/repos/{ris.RELAY}/actions/jobs/9002/logs"] = job_log(logged)
        return ris.build_plan(forge, self.TAG_, {k: ris.normalise_pem(v) for k, v in PINNED.items()}, registry_check=registry)

    def refused(self, fragment, **changed):
        with self.assertRaises(ris.Refused) as cm:
            self.plan(**changed)
        self.assertIn(fragment, str(cm.exception), changed)

    def each_needs_its_own_line_and_digest(self, repos):
        """Every one of `repos` needs its own IMAGE line in the run, and its digest in the registry."""
        for repo in repos:
            others = [f"IMAGE {r} {d}" for r, d in self.DIGESTS_.items() if r != repo]
            self.refused("not exactly one per signed image", logged=others)
            self.refused("not exactly one per signed image", logged=[*others, f"IMAGE {repo} sha256:" + "8" * 64])
            self.refused(f"{repo}@", registry=lambda r, d, gone=repo: "" if r == gone else d)
            self.refused(f"{repo}@", registry=lambda r, d, other=repo: "sha256:" + "8" * 64 if r == other else d)


class PlanV030Test(LinePlanTest):
    """A v0.30 release: v0.18's four, then the VM-per-agent provider's guest artifact LAST."""
    TAG_, DIGESTS_ = TAG30, DIGESTS30

    def test_the_guest_artifact_is_frozen_last(self):
        images = self.plan()["images"]
        self.assertEqual(images, [{"repo": r, "digest": d} for r, d in DIGESTS30.items()])
        self.assertEqual([i["repo"] for i in images], [*DIGESTS18, "relay/vm-guest"])

    def test_an_asset_without_the_guest_artifact_with_more_or_in_another_order_is_refused(self):
        more = {**DIGESTS30, "relay/vm-agent": "sha256:" + "7" * 64}
        for digests in (DIGESTS18, more, dict(reversed(DIGESTS30.items()))):
            self.refused("in that order", digests=digests)

    def test_the_guest_artifact_needs_its_own_line_in_the_run_and_its_digest_in_the_registry(self):
        self.each_needs_its_own_line_and_digest([GUEST])

    def test_a_release_that_offers_the_vm_agent_images_is_refused_before_a_token_is_minted(self):
        """`sign v0.30.0 --execute` of a release that is consistent in itself: its asset, its run and the registry all
        have v0.31's seven. Only the line's own set refuses it, and nothing after the plan runs."""
        import io
        from contextlib import redirect_stderr, redirect_stdout
        reached = []
        names = ("load_pinned_keys", "build_plan", "execute")
        saved, from_git = {n: getattr(ris, n) for n in names}, ris.Forge.__dict__["from_git_credentials"]

        def run(tag, digests):
            err = io.StringIO()
            ris.Forge.from_git_credentials = staticmethod(lambda: FakeForge(tag, digests))
            ris.load_pinned_keys = lambda: {k: ris.normalise_pem(v) for k, v in PINNED.items()}
            ris.build_plan = lambda forge, t, pinned: saved["build_plan"](forge, t, pinned, registry_check=registry_ok)
            ris.execute = lambda plan, pinned: reached.append(plan["tag"]) or {"result": {"ok": True}}
            try:
                with redirect_stderr(err), redirect_stdout(io.StringIO()):
                    return ris.main(["sign", tag, "--execute"]), err.getvalue()
            finally:
                ris.Forge.from_git_credentials = from_git
                for n, v in saved.items():
                    setattr(ris, n, v)
        # The same seven pass under v0.31, and the five under v0.30.
        self.assertEqual((run(TAG31, DIGESTS31), run(TAG30, DIGESTS30), reached), ((0, ""), (0, ""), [TAG31, TAG30]))
        reached.clear()
        one = [{k: v for k, v in DIGESTS31.items() if k != repo} for repo in (AGENT, INSTALLER)]
        for digests in (DIGESTS31, *one):
            code, err = run(TAG30, digests)
            self.assertEqual((code, reached), (1, []), list(digests))
            self.assertIn("REFUSED: signedImages does not list exactly", err)


class PlanV031Test(LinePlanTest):
    """A v0.31 release: v0.18's four, then the VM-per-agent provider's three: the agent of a VM site, its installer, and
    the guest artifact LAST."""
    TAG_, DIGESTS_ = TAG31, DIGESTS31

    def test_seven_are_frozen_the_guest_artifact_last(self):
        images = self.plan()["images"]
        self.assertEqual(images, [{"repo": r, "digest": d} for r, d in DIGESTS31.items()])
        self.assertEqual([i["repo"] for i in images], [*DIGESTS18, "relay/vm-agent", "relay/vm-agent-install", "relay/vm-guest"])

    def test_an_asset_with_fewer_with_more_or_in_another_order_is_refused(self):
        without = [{k: v for k, v in DIGESTS31.items() if k != repo} for repo in (AGENT, INSTALLER, GUEST)]
        more = {**DIGESTS31, "relay/vm-provider-cli": "sha256:" + "8" * 64}
        swapped = {k: DIGESTS31[k] for k in (*DIGESTS18, INSTALLER, AGENT, GUEST)}
        # DIGESTS30: the five that a v0.31 release cut from a tree with v0.30's list would name. {}: a release that names none.
        for digests in ({}, *without, DIGESTS30, DIGESTS18, more, swapped, dict(reversed(DIGESTS31.items()))):
            self.refused("in that order", digests=digests)

    def test_a_made_up_release_that_names_no_image_names_none(self):
        # With v0.17's three in the place of {}, the case above would be refused in the same words.
        forge = FakeForge(self.TAG_, {})
        self.assertEqual((forge.digests, json.loads(forge.asset)["signedImages"]), ({}, []))

    def test_each_of_the_three_needs_its_own_line_in_the_run_and_its_digest_in_the_registry(self):
        self.each_needs_its_own_line_and_digest([AGENT, INSTALLER, GUEST])


class PlanV032Test(PlanV031Test):
    """A v0.32 release: the same seven as v0.31, in the same order."""
    TAG_ = TAG32


if __name__ == "__main__":
    unittest.main()
