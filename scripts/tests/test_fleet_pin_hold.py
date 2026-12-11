"""scripts/fleet_pin_hold.py: the W8 fleet-pin hold (platform PCO-07 / W8-A3, ailab#2191) in the owner merge gate.

The module reads only files and asks the gate for every read, so these tests answer its requests from a fake
forge (the hold file on ailab main, the platform PR, its file list, raw files at a commit, the commits API's
`sha=X&not=FROZEN` ancestry answer) and a fake registry.chifor.me (content-addressed: every digest is the sha256
of the body served for it), until it prints a verdict. Nothing leaves the process. The gate's wiring is tested
through the real script in test_gitea_owner_merge.py.
"""
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import tempfile
import unittest

_PATH = pathlib.Path(__file__).resolve().parents[1] / "fleet_pin_hold.py"
_spec = importlib.util.spec_from_file_location("fleet_pin_hold", _PATH)
hold_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hold_mod)

HEAD = "8a8daed88aa05197de65bfd2d97af00aa740f250"
MERGE_BASE = "7" * 40
FROZEN = "f" * 40
OLD = "0" * 40     # the pins' commit before the PR
BEFORE = "b" * 40  # an ancestor of FROZEN (a W7-compatible fix)
AFTER = "a" * 40   # not an ancestor of FROZEN (T15's merge or later)
D1, D2, D3 = ("sha256:" + c * 64 for c in "123")  # digests the registry does not have
VALUES = "deploy/helm/values/providers/ailab.yaml"
WORKER = "deploy/components/workers/workflow-worker.yaml"
PR = 7
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def _digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


class Registry:
    """registry.chifor.me's /v2 reads: path -> body."""

    def __init__(self):
        self.bodies = {}

    def add(self, revision, repo="strive/workflow", index=True, label=True, arch="amd64"):
        """An image whose config carries REVISION as its revision label; its (index) digest."""
        cfg = json.dumps({"architecture": arch, "os": "linux",
                          "config": {"Labels": {hold_mod.REVISION: revision} if label else {}}}).encode()
        man = json.dumps({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "layers": [],
                          "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                                     "digest": _digest(cfg), "size": len(cfg)}}).encode()
        self.bodies[f"/v2/{repo}/blobs/{_digest(cfg)}"] = cfg
        self.bodies[f"/v2/{repo}/manifests/{_digest(man)}"] = man
        if not index:
            return _digest(man)
        idx = json.dumps({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
            {"mediaType": OCI_MANIFEST, "digest": _digest(man), "size": len(man),
             "platform": {"architecture": arch, "os": "linux"}},
            {"mediaType": OCI_MANIFEST, "digest": "sha256:" + "e" * 64, "size": 1,  # a build attestation
             "platform": {"architecture": "unknown", "os": "unknown"}}]}).encode()
        self.bodies[f"/v2/{repo}/manifests/{_digest(idx)}"] = idx
        return _digest(idx)


REG = Registry()
I_BEFORE, I_AFTER, I_FROZEN = REG.add(BEFORE), REG.add(AFTER), REG.add(FROZEN)
assert REG.add(BEFORE, repo="strive/web") == I_BEFORE  # content-addressed: the same image in a second repository


def values_pin(digest, sha):
    return f'  image: {{ digest: "{digest}" }} # platform main @ sha-{sha}'


def worker_pin(digest, sha):
    return f"          image: registry.chifor.me/strive/workflow@{digest} # platform main @ sha-{sha}"


def doc(*lines):
    return "\n".join(lines) + "\n"


VALUES_BASE = doc("workflow:", "  # Previous image: " + D3, values_pin(D1, OLD), "  replicas: 1")
WORKER_BASE = doc("spec:", "  containers:", worker_pin(D1, OLD), "    - name: x")
KEYCLOAK_BASE = doc("keycloak:", "  image:", "    registry: registry.chifor.me", "    repository: strive/keycloak",
                    "    # Current cohort.", f'    digest: "{D1}" # platform main @ sha-{OLD}', "  replicas: 1")


def bump(base, old_line, new_line, path=WORKER):
    return (path, "changed", base, base.replace(old_line, new_line), "")


def hold(state="active", frozen=FROZEN, fleet_pin_pr=None, allow=(), fleet_pin_head=None):
    h = {"record": "ailab#2191", "state": state, "frozen_main": frozen if state == "active" else None,
         "fleet_pin_pr": fleet_pin_pr, "allow": list(allow)}
    if fleet_pin_head is not None:
        h["fleet_pin_head"] = fleet_pin_head
    return h


class Forge:
    """The forge and the registry as the gate's readers see them. A body is saved as NAME; a failure as
    NAME.failed (`HTTP 404`)."""

    def __init__(self, hold_doc, changes=(), ancestors=(BEFORE,), unknown=(), fail=(), head=HEAD, files=None,
                 changed_files=None, merge_base=MERGE_BASE, registry=REG, tamper=()):
        self.hold = hold_doc  # a dict, or a raw string for a malformed file
        self.changes = list(changes)  # (path, status, base text or None, head text or None, previous path)
        self.ancestors, self.unknown, self.fail = set(ancestors), set(unknown), set(fail)
        self.head, self.merge_base = head, merge_base
        self.files, self.changed_files = files, changed_files
        self.registry, self.tamper = registry, set(tamper)
        self.reads = []

    def file_list(self):
        if self.files is not None:
            return self.files
        out = []
        for path, status, _base, _head, prev in self.changes:
            f = {"filename": path, "status": status,
                 "raw_url": f"https://git.chifor.me/cchifor/platform/raw/commit/{self.head}/{path}"}
            if prev:
                f["previous_filename"] = prev
            out.append(f)
        return out

    def answer(self, kind, path):
        self.reads.append(f"{kind} {path}")
        for frag in self.fail:
            if frag in path:
                return None, "HTTP 502"
        if kind == "REG":
            body = self.registry.bodies.get(path) if self.registry else None
            if body is None:
                return None, "HTTP 404" if self.registry else "HTTP 000"
            return (body + b" " if path in self.tamper else body), None
        if path == hold_mod.HOLD_READ:
            return (self.hold if isinstance(self.hold, str) else json.dumps(self.hold)), None
        pre = hold_mod.PLATFORM
        if path == f"{pre}/pulls/{PR}":
            files = self.file_list()
            return json.dumps({"number": PR, "head": {"sha": self.head}, "merge_base": self.merge_base,
                               "changed_files": len(files) if self.changed_files is None else self.changed_files}), None
        if path == f"{pre}/pulls/{PR}/files":
            return json.dumps(self.file_list()), None
        if path.startswith(f"{pre}/raw/"):
            name, _, ref = path[len(pre) + 5:].partition("?ref=")
            for p, _status, base, head, prev in self.changes:
                if ref == self.head and name == p and head is not None:
                    return head, None
                if ref == self.merge_base and name == (prev or p) and base is not None:
                    return base, None
            return None, "HTTP 404"
        if path.startswith(f"{pre}/commits?"):
            q = dict(kv.split("=", 1) for kv in path.split("?", 1)[1].split("&"))
            if q["sha"] in self.unknown:
                return None, "HTTP 404"
            return json.dumps([] if q["sha"] in self.ancestors or q["sha"] == q["not"] else [{"sha": q["sha"]}]), None
        raise AssertionError(f"unexpected read {kind} {path}")


class HoldTest(unittest.TestCase):
    def verdict(self, forge, pr=PR, head=HEAD):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for _ in range(10):
            out = hold_mod.step(d, pr, head)
            if not out[0].startswith(("GET ", "PAGES ", "REG ")):
                self.assertEqual(len(out), 1, out)
                return out[0]
            for line in out:
                kind, name, path = line.split(" ", 2)
                body, err = forge.answer(kind, path)
                data = (err or body).encode() if isinstance(err or body, str) else body
                with open(os.path.join(d, name + (".failed" if err else "")), "wb") as f:
                    f.write(data)
        self.fail("no verdict after 10 passes")

    def ancestry_reads(self, forge):
        return [r for r in forge.reads if "/commits?" in r]

    def registry_reads(self, forge):
        return [r for r in forge.reads if r.startswith("REG ")]

    # -- armed and released: no behaviour change ------------------------------------------------------------
    def test_armed_and_released_are_a_no_op(self):
        for state in ("armed", "released"):
            forge = Forge(hold(state), changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(D2, AFTER))])
            v = self.verdict(forge)
            self.assertTrue(v.startswith(f"OFF ailab#2191 is {state}"), v)
            self.assertEqual(forge.reads, [f"GET {hold_mod.HOLD_READ}"], "nothing but the hold file is read")

    def test_the_committed_hold_file_is_valid(self):
        # The committed record moves through its states by reviewed PRs (owner-credentials.md "The W8 fleet-pin
        # hold": activate, allow, designate, release), so this checks that the gate accepts whatever state it is
        # in: no CR, exactly the record's keys, and parse_hold's own validation.
        path = pathlib.Path(__file__).resolve().parents[1] / "owner-ops" / "w8-fleet-pin-hold.json"
        raw = path.read_bytes()
        self.assertNotIn(b"\r", raw)
        h = json.loads(raw)
        self.assertLessEqual({"record", "state", "frozen_main", "fleet_pin_pr", "allow"}, set(h))
        self.assertLessEqual(set(h), {"record", "state", "frozen_main", "fleet_pin_pr", "fleet_pin_head", "allow",
                                      "release"})
        if h["state"] == "released" and "release" in h:
            self.assertEqual(set(h["release"]), {"at", "by", "reason", "for_pr", "for_head"})
        self.assertEqual(h["record"], "ailab#2191")
        self.assertEqual(hold_mod.parse_hold(raw.decode("utf-8")), h)
        if h["state"] == "armed":
            self.assertEqual((h["frozen_main"], h["fleet_pin_pr"], h["allow"]), (None, None, []))

    # -- active: provenance ---------------------------------------------------------------------------------
    def test_active_pin_from_an_ancestor_of_the_frozen_point_passes(self):
        forge = Forge(hold(), changes=[
            bump(VALUES_BASE, values_pin(D1, OLD), values_pin(I_BEFORE, BEFORE), VALUES),
            bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_BEFORE, BEFORE))])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK ailab#2191 is ACTIVE"), v)
        self.assertIn("2 changed fleet pin line(s), none held (2 before the frozen point; every digest's "
                      "org.opencontainers.image.revision is its provenance)", v)
        self.assertEqual(len(self.ancestry_reads(forge)), 1, "one ancestry read per distinct commit")
        self.assertIn(f"sha={BEFORE}&not={FROZEN}", self.ancestry_reads(forge)[0])
        # index, linux/amd64 manifest, config: once for the two lines that pin the same image
        self.assertEqual(len(self.registry_reads(forge)), 3, self.registry_reads(forge))

    def test_active_pin_at_the_frozen_point_itself_passes_without_an_ancestry_read(self):
        forge = Forge(hold(), changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_FROZEN, FROZEN))])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK "), v)
        self.assertIn("1 at the frozen point", v)
        self.assertEqual(self.ancestry_reads(forge), [])

    def test_active_pin_after_the_frozen_point_is_refused_with_file_line_sha_and_rule(self):
        forge = Forge(hold(), changes=[bump(VALUES_BASE, values_pin(D1, OLD), values_pin(I_AFTER, AFTER), VALUES)])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE ailab#2191 is ACTIVE"), v)
        self.assertIn(f"{VALUES}:3 sha-{AFTER} is not frozen_main or an ancestor of it", v)
        self.assertIn(FROZEN, v)
        self.assertIn("rule: while the hold is active", v)
        self.assertIn("allow", v)
        self.assertIn("fleet_pin_pr", v)
        self.assertIn("reviewed ailab PR", v)

    def test_one_held_pin_refuses_the_pr_even_when_others_pass(self):
        forge = Forge(hold(), changes=[
            bump(VALUES_BASE, values_pin(D1, OLD), values_pin(I_BEFORE, BEFORE), VALUES),
            bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_AFTER, AFTER))])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn("1 held:", v)
        self.assertIn(f"{WORKER}:3 sha-{AFTER}", v)

    def test_active_allow_listed_commit_passes(self):
        allow = [{"sha": AFTER, "reason": "W7-compatible MCP system-providers fix", "approved": "2026-12-08 owner"}]
        forge = Forge(hold(allow=allow), changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_AFTER, AFTER))])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK "), v)
        self.assertIn("1 allow-listed", v)
        self.assertEqual(self.ancestry_reads(forge), [])

    def test_the_designated_fleet_pin_pr_is_exempt_from_the_frozen_point_only(self):
        # T29 moves the fleet past the frozen point: no ancestry rule, but every digest must still be verified.
        forge = Forge(hold(fleet_pin_pr=PR), changes=[
            bump(VALUES_BASE, values_pin(D1, OLD), values_pin(I_AFTER, AFTER), VALUES),
            bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_AFTER, AFTER))])
        v = self.verdict(forge)
        self.assertTrue(v.startswith(f"OK ailab#2191 is ACTIVE (frozen at platform main {FROZEN}); #{PR} is the "
                                     "designated W8 fleet-pin PR (fleet_pin_pr): 2 changed fleet pin line(s), none "
                                     "held (2 in the W8 fleet pin; every digest's org.opencontainers.image.revision "
                                     "is its provenance)"), v)
        self.assertEqual(self.ancestry_reads(forge), [])
        self.assertEqual(len(self.registry_reads(forge)), 3, "its digests are read and verified")
        tag = "          image: registry.chifor.me/strive/workflow:sha-" + AFTER[:12]
        held = [
            (worker_pin(I_AFTER, BEFORE), f"has org.opencontainers.image.revision={AFTER}, not the provenance "
                                          f"sha-{BEFORE}"),
            (worker_pin(D2, AFTER), f"registry.chifor.me did not serve strive/workflow manifests/{D2} (HTTP 404)"),
            ("          image: registry.chifor.me/strive/workflow@" + I_AFTER, "provenance"),
            (tag, "without a digest"),
            ("          image: SET-BY-RENDERER", "removed with no digest pin to replace them"),
        ]
        for line, text in held:
            forge = Forge(hold(fleet_pin_pr=PR), changes=[bump(WORKER_BASE, worker_pin(D1, OLD), line)])
            v = self.verdict(forge)
            self.assertTrue(v.startswith("REFUSE "), (line, v))
            self.assertIn(f"#{PR} is the designated W8 fleet-pin PR", v)
            self.assertIn(text, v)
            self.assertEqual(self.ancestry_reads(forge), [])

    def test_a_designation_pinned_to_a_head_applies_at_that_head_only(self):
        change = bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_AFTER, AFTER))
        at_head = self.verdict(Forge(hold(fleet_pin_pr=PR, fleet_pin_head=HEAD), changes=[change]))
        self.assertTrue(at_head.startswith("OK "), at_head)
        self.assertIn(f"#{PR} is the designated W8 fleet-pin PR", at_head)
        # The PR is at HEAD, but the record names another head: a push after the designation is not exempt.
        other = "c" * 40
        moved = self.verdict(Forge(hold(fleet_pin_pr=PR, fleet_pin_head=other), changes=[change]))
        self.assertTrue(moved.startswith("REFUSE "), moved)
        self.assertIn(f"#{PR} is the W8 fleet-pin PR only at {other}, not at {HEAD} (fleet_pin_head)", moved)
        self.assertNotIn("is the designated W8 fleet-pin PR", moved)

    def test_a_release_for_one_head_does_not_cover_another_head_of_that_pr(self):
        rel = {"at": "2026-12-11T18:15Z", "by": "owner", "reason": "test", "for_pr": PR, "for_head": HEAD}
        released = dict(hold(state="released"), release=rel)
        change = bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_AFTER, AFTER))
        self.assertTrue(self.verdict(Forge(released, changes=[change])).startswith("OFF "))
        other = self.verdict(Forge(dict(released, release=dict(rel, for_pr=PR + 1)), changes=[change]))
        self.assertTrue(other.startswith("OFF "), other)
        moved = self.verdict(Forge(dict(released, release=dict(rel, for_head="c" * 40)), changes=[change]))
        self.assertTrue(moved.startswith("REFUSE "), moved)
        self.assertIn(f"released for #{PR} at {'c' * 40} only, not at {HEAD}", moved)

    def test_another_pr_than_the_fleet_pin_pr_is_still_held(self):
        forge = Forge(hold(fleet_pin_pr=PR + 1),
                      changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_AFTER, AFTER))])
        self.assertTrue(self.verdict(forge).startswith("REFUSE "))

    def test_active_changed_pin_without_provenance_is_refused(self):
        bare = "          image: registry.chifor.me/strive/workflow@" + I_BEFORE
        short = worker_pin(I_BEFORE, BEFORE[:8])
        for line, why in ((bare, "has no `# platform main @ sha-<40 hex>` provenance"),
                          (short, f"(sha-{BEFORE[:8]} is not a full sha)")):
            forge = Forge(hold(), changes=[bump(WORKER_BASE, worker_pin(D1, OLD), line)])
            v = self.verdict(forge)
            self.assertTrue(v.startswith("REFUSE "), v)
            self.assertIn(f"{WORKER}:3 ", v)
            self.assertIn(why, v)
            self.assertEqual(self.ancestry_reads(forge), [])
            self.assertEqual(self.registry_reads(forge), [])

    def test_active_unchanged_pins_are_ignored(self):
        # Both pins already descend from the frozen point (as after a release): a PR that leaves them alone, edits
        # another line and moves one of them, changes no fleet pin.
        base = doc("workflow:", values_pin(D1, AFTER), "  replicas: 1", "web:", values_pin(D2, AFTER))
        head = doc("web:", values_pin(D2, AFTER), "workflow:", values_pin(D1, AFTER), "  replicas: 2")
        forge = Forge(hold(), changes=[(VALUES, "changed", base, head, "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK ") and v.endswith("the PR changes no fleet pin line"), v)
        self.assertEqual(self.ancestry_reads(forge) + self.registry_reads(forge), [])

    def test_a_new_copy_of_an_existing_pin_line_is_a_change(self):
        base = doc(worker_pin(I_AFTER, AFTER))
        forge = Forge(hold(), changes=[(WORKER, "changed", base, doc(worker_pin(I_AFTER, AFTER), worker_pin(I_AFTER, AFTER)),
                                        "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn(f"{WORKER}:2 sha-{AFTER}", v)

    def test_third_party_images_comments_and_other_files_are_not_fleet_pins(self):
        rclone = "deploy/components/ci-objectstore/expiry-cronjob.yaml"
        forge = Forge(hold(), changes=[
            (rclone, "changed", doc("  image: rclone/rclone:1.75.1@" + D1), doc("  image: rclone/rclone:1.76.0"), ""),
            (VALUES, "changed", VALUES_BASE, VALUES_BASE.replace("  # Previous image: " + D3,
                                                                 "  # Previous image: " + D2 + " sha-" + AFTER)
             + '    - { name: APP__AIRLOCK__WORKLOAD_IO_IMAGE, value: "registry.chifor.me/library/busybox@' + D2
             + '" }\n' + "    digest: " + "9" * 64 + "\n", ""),
            ("deploy/components/workers/digest-worker.yaml", "changed", doc("    value: /etc/strive/a"),
             doc("    value: /etc/strive/b", '    value: "https://auth.strive.place/realms/strive/x"'), ""),
            ("services/airlock/config/app_templates.yaml", "changed", None, None, "")])
        v = self.verdict(forge)
        self.assertTrue(v.endswith("the PR changes no fleet pin line"), v)
        self.assertFalse([r for r in forge.reads if "app_templates" in r], "out-of-scope files are not read")

    def test_added_copied_and_moved_in_files_count_every_pin(self):
        added = "deploy/components/workers/new-worker.yaml"
        copied = "deploy/components/workers/copied-worker.yaml"
        moved = "deploy/components/workers/moved-worker.yaml"
        forge = Forge(hold(), changes=[
            (added, "added", None, doc(worker_pin(I_BEFORE, BEFORE)), ""),
            (copied, "copied", None, doc(worker_pin(I_BEFORE, BEFORE)), ""),
            (moved, "renamed", doc(worker_pin(I_AFTER, AFTER)), doc(worker_pin(I_AFTER, AFTER)),
             "deploy/elsewhere/w.yaml")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn("1 held:", v)
        self.assertIn(f"{moved}:1 sha-{AFTER}", v)
        self.assertFalse([r for r in forge.reads if f"?ref={MERGE_BASE}" in r], "no base read for a new file")

    def test_a_rename_inside_the_pin_files_changes_nothing_and_a_deletion_is_not_read(self):
        old, new = "deploy/components/workers/a.yaml", "deploy/components/workers/b.yaml"
        forge = Forge(hold(), changes=[(new, "renamed", WORKER_BASE, WORKER_BASE, old),
                                       ("deploy/components/workers/gone.yaml", "deleted", None, None, "")])
        v = self.verdict(forge)
        self.assertTrue(v.endswith("the PR changes no fleet pin line"), v)
        self.assertFalse([r for r in forge.reads if "gone.yaml" in r])

    def test_a_commit_the_forge_does_not_know_is_refused(self):
        forge = Forge(hold(), unknown={AFTER}, changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_AFTER, AFTER))])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn(f"sha-{AFTER} is not a commit of cchifor/platform", v)

    def test_a_failed_forge_read_is_readfail(self):
        change = bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_AFTER, AFTER))
        for frag in ("/commits?", "/raw/deploy", "/pulls/7/files", "w8-fleet-pin-hold.json"):
            forge = Forge(hold(), changes=[change], fail={frag})
            v = self.verdict(forge)
            self.assertTrue(v.startswith("READFAIL "), (frag, v))
            self.assertIn("HTTP 502", v)

    def test_a_file_list_of_another_head_or_an_incomplete_one_is_refused(self):
        change = bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_BEFORE, BEFORE))
        stale = Forge(hold(), changes=[change])
        stale.files = [dict(f, raw_url=f["raw_url"].replace(HEAD, OLD)) for f in stale.file_list()]
        self.assertIn("file list is not at", self.verdict(stale))
        short = Forge(hold(), changes=[change], changed_files=101)
        self.assertIn("file list is incomplete (1 listed, changed_files=101)", self.verdict(short))
        moved = Forge(hold(), changes=[change], head=OLD)
        self.assertIn(f"head is no longer {HEAD}", self.verdict(moved))
        no_base = Forge(hold(), changes=[change], merge_base="")
        self.assertIn("no merge base", self.verdict(no_base))

    def test_a_malformed_hold_is_refused(self):
        bad = [
            "not json",
            json.dumps([]),
            json.dumps(dict(hold(), state="on")),
            json.dumps(dict(hold(), frozen_main=None)),
            json.dumps(dict(hold(), frozen_main=FROZEN[:12])),
            json.dumps(dict(hold(), fleet_pin_pr="7")),
            json.dumps(dict(hold(), fleet_pin_pr=True)),
            json.dumps(dict(hold(fleet_pin_pr=PR), fleet_pin_head=HEAD[:12])),
            json.dumps(dict(hold(fleet_pin_pr=PR), fleet_pin_head=7)),
            json.dumps(dict(hold(), fleet_pin_head=HEAD)),  # a head without a PR
            json.dumps(dict(hold(), release={"at": "x", "by": "y", "reason": "z", "for_pr": PR, "for_head": HEAD})),
            json.dumps(dict(hold(state="released"), release={"at": "x", "by": "y", "reason": "z", "for_pr": PR})),
            json.dumps(dict(hold(state="released"), release={"at": "x", "by": "", "reason": "z", "for_pr": PR,
                                                             "for_head": HEAD})),
            json.dumps(dict(hold(), allow={"sha": AFTER})),
            json.dumps(dict(hold(), allow=[{"sha": AFTER, "reason": "x"}])),
            json.dumps(dict(hold(), allow=[{"sha": AFTER[:8], "reason": "x", "approved": "y"}])),
        ]
        for text in bad:
            v = self.verdict(Forge(text))
            self.assertTrue(v.startswith(f"REFUSE {hold_mod.HOLD_FILE} on ailab main is malformed"), (text, v))

    # -- active: the digest must be the image built from its provenance (OCI revision label) ----------------
    def test_a_new_digest_that_keeps_an_old_provenance_comment_is_refused(self):
        # Codex's finding on #2193: the digest moves to an image built after the frozen point, the comment still
        # names an ancestor. The commit check alone would pass it.
        forge = Forge(hold(), changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_AFTER, BEFORE))])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn(f"{WORKER}:3 strive/workflow@{I_AFTER} has org.opencontainers.image.revision={AFTER}, "
                      f"not the provenance sha-{BEFORE}", v)

    def test_an_allow_listed_commit_still_needs_the_digest_to_match(self):
        allow = [{"sha": AFTER, "reason": "fix", "approved": "2026-12-08 owner"}]
        forge = Forge(hold(allow=allow), changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_BEFORE, AFTER))])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn(f"revision={BEFORE}, not the provenance sha-{AFTER}", v)

    def test_a_missing_label_a_wrong_platform_and_a_single_arch_image(self):
        reg = Registry()
        no_label, arm_only, single = (reg.add(BEFORE, label=False), reg.add(BEFORE, arch="arm64"),
                                      reg.add(BEFORE, index=False))
        cases = ((no_label, "REFUSE ", "revision=<missing>, not the provenance"),
                 (arm_only, "REFUSE ", "has no single linux/amd64 image"),
                 (single, "OK ", "1 before the frozen point"))
        for digest, word, text in cases:
            forge = Forge(hold(), registry=reg,
                          changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(digest, BEFORE))])
            v = self.verdict(forge)
            self.assertTrue(v.startswith(word), (digest, v))
            self.assertIn(text, v)

    def test_an_unreachable_registry_or_an_unknown_digest_refuses(self):
        for registry, digest, text in ((None, I_BEFORE, "(HTTP 000)"), (REG, D2, "(HTTP 404)")):
            forge = Forge(hold(), registry=registry,
                          changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(digest, BEFORE))])
            v = self.verdict(forge)
            self.assertTrue(v.startswith("REFUSE "), v)
            self.assertIn(f"registry.chifor.me did not serve strive/workflow manifests/{digest} {text}", v)

    def test_a_registry_answer_that_does_not_match_its_digest_refuses(self):
        forge = Forge(hold(), tamper={f"/v2/strive/workflow/manifests/{I_BEFORE}"},
                      changes=[bump(WORKER_BASE, worker_pin(D1, OLD), worker_pin(I_BEFORE, BEFORE))])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn(f"answer for strive/workflow manifests/{I_BEFORE} does not match that digest", v)

    def test_a_values_block_digest_is_read_from_its_blocks_repository_and_registry(self):
        reg = Registry()
        kc = reg.add(BEFORE, repo="strive/keycloak")
        old = f'    digest: "{D1}" # platform main @ sha-{OLD}'
        forge = Forge(hold(), registry=reg, changes=[bump(KEYCLOAK_BASE, old, f'    digest: "{kc}" # platform main '
                                                                              f"@ sha-{BEFORE}", VALUES)])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK "), v)
        self.assertTrue(all("/v2/strive/keycloak/" in r for r in self.registry_reads(forge)), forge.reads)
        elsewhere = KEYCLOAK_BASE.replace("registry: registry.chifor.me", "registry: ghcr.io")
        forge = Forge(hold(), registry=reg, changes=[bump(elsewhere, old, f'    digest: "{kc}" # platform main '
                                                                          f"@ sha-{BEFORE}", VALUES)])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn("ghcr.io/strive/keycloak is not an image the hold can verify", v)

    def test_pin_refs_name_each_lines_images(self):
        lines = ["workflow:", values_pin(D1, OLD), "keycloakSync:", "  image:", f'    digest: "{D2}"',
                 '    - { name: X, value: "{\\"image\\":\\"registry.chifor.me/strive/app-runner@' + D1
                 + '\\"},{\\"image\\":\\"registry.chifor.me/strive/app-runner@' + D2 + '\\"}" }']
        self.assertEqual(hold_mod.pin_refs(VALUES, lines, 1), [("registry.chifor.me", "strive/workflow", D1)])
        self.assertEqual(hold_mod.pin_refs(VALUES, lines, 4), [("registry.chifor.me", "strive/keycloak-realm-sync", D2)])
        self.assertEqual(hold_mod.pin_refs(VALUES, lines, 5), [("registry.chifor.me", "strive/app-runner", D1),
                                                               ("registry.chifor.me", "strive/app-runner", D2)])
        self.assertEqual(hold_mod.pin_refs(WORKER, [worker_pin(D1, OLD)], 0),
                         [("registry.chifor.me", "strive/workflow", D1)])

    # -- active: a changed platform image reference must be a digest -----------------------------------------
    def test_a_digest_turned_into_a_tag_is_refused(self):
        tag = "          image: registry.chifor.me/strive/workflow:sha-" + AFTER[:12]
        cases = [
            (bump(WORKER_BASE, worker_pin(D1, OLD), tag), f"{WORKER}:3 names the platform image "
                                                          f"registry.chifor.me/strive/workflow:sha-{AFTER[:12]} without a digest"),
            (bump(VALUES_BASE, values_pin(D1, OLD), '  image: { tag: "sha-abc" }', VALUES),
             f'{VALUES}:3 sets an image to {{ tag: "sha-abc" }}, not to a digest'),
            (bump(KEYCLOAK_BASE, "    # Current cohort.", '    tag: "26.0"', VALUES),
             f"{VALUES}:5 sets an image's tag to \"26.0\", not a digest"),
            (bump(KEYCLOAK_BASE, "repository: strive/keycloak", "repository: strive/keycloak-next", VALUES),
             f"{VALUES}:4 names the platform image strive/keycloak-next without a digest"),
            (bump(KEYCLOAK_BASE, "repository: strive/keycloak", "repository: other/keycloak", VALUES),
             f"{VALUES}:4 sets an image's repository to other/keycloak, not a digest"),
            (bump(KEYCLOAK_BASE, f'"{D1}"', '""', VALUES), "sets an image's digest to \"\", not a digest"),
            (bump(VALUES_BASE, "  replicas: 1",
                  '  - { name: RUNNER, value: "registry.chifor.me/strive/app-runner:latest" }', VALUES),
             "names the platform image registry.chifor.me/strive/app-runner:latest without a digest"),
        ]
        for change, text in cases:
            v = self.verdict(Forge(hold(), changes=[change]))
            self.assertTrue(v.startswith("REFUSE "), (text, v))
            self.assertIn(text, v)

    def test_a_digest_pin_removed_without_a_digest_replacement_is_refused(self):
        cases = [
            bump(WORKER_BASE, worker_pin(D1, OLD), "          image: SET-BY-RENDERER"),
            bump(WORKER_BASE, worker_pin(D1, OLD) + "\n", ""),
            bump(VALUES_BASE, values_pin(D1, OLD) + "\n", "", VALUES),
            bump(KEYCLOAK_BASE, f'    digest: "{D1}" # platform main @ sha-{OLD}\n', "", VALUES),
        ]
        for change in cases:
            v = self.verdict(Forge(hold(), changes=[change]))
            self.assertTrue(v.startswith("REFUSE "), (change, v))
            self.assertIn("digest pin(s) of strive/", v)
            self.assertIn("removed with no digest pin to replace them (merge base", v)

    def test_a_pin_moved_to_another_file_is_not_a_removal(self):
        other = "deploy/components/workers/split-worker.yaml"
        forge = Forge(hold(), changes=[bump(WORKER_BASE, worker_pin(D1, OLD) + "\n", ""),
                                       (other, "added", None, doc(worker_pin(I_BEFORE, BEFORE)), "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK "), v)

    # -- every spelling of a platform image reference is seen (reviewer-codex on #2193) ------------------------
    def added(self, line, path=WORKER, base=WORKER_BASE):
        """The verdict on a PR that only ADDS LINE to the file at PATH (nothing removed, nothing else changed)."""
        return self.verdict(Forge(hold(), changes=[(path, "changed", base, base + line + "\n", "")]))

    def test_a_tag_next_to_a_digest_is_a_digest_pin(self):
        ref = f"registry.chifor.me/strive/workflow:latest@{I_BEFORE}"
        # without provenance: refused (it used to read as "changes no fleet pin line")
        v = self.added(f"          image: {ref}")
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn(f"{WORKER}:5 has no `# platform main @ sha-<40 hex>` provenance", v)
        # with its provenance and a matching revision label: held like any other digest pin, and it passes
        v = self.added(f"          image: {ref} # platform main @ sha-{BEFORE}")
        self.assertTrue(v.startswith("OK ") and "1 before the frozen point" in v, v)
        # the tag does not vouch for anything: a digest of another build is refused
        v = self.added(f"          image: registry.chifor.me/strive/workflow:sha-{BEFORE[:12]}@{I_AFTER} "
                       f"# platform main @ sha-{BEFORE}")
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn(f"revision={AFTER}, not the provenance sha-{BEFORE}", v)

    def test_every_spelling_of_a_platform_digest_without_provenance_is_refused(self):
        d = I_BEFORE
        shapes = [
            f'          image: "registry.chifor.me/strive/workflow@{d}"',
            f"          image: 'registry.chifor.me/strive/workflow:v1@{d}'",
            f"        - image: registry.chifor.me/strive/workflow@{d}",
            f"        - {{ name: w, image: registry.chifor.me/strive/workflow@{d} }}",
            f"          image: &wf registry.chifor.me/strive/workflow@{d}",
            f"          image: Registry.Chifor.Me/strive/workflow@{d}",
            f"          image: registry.chifor.me:443/strive/workflow@{d}",
            f"          image: 192.168.0.36:5000/strive/workflow@{d}",
            f"          image: localhost:5000/strive/workflow@{d}",
            f"          image: localhost/strive/workflow@{d}",
            f"          image: strive/workflow@{d}",
            f"          image: docker.io/strive/workflow@{d}",
            f'          "image": "registry.chifor.me/strive/workflow@{d}"',
            '          value: "{\\"image\\":\\"registry.chifor.me/strive/workflow@' + d + '\\"}"',
            f"            registry.chifor.me/strive/workflow@{d}",  # the continuation of an `image: >-` scalar
            f'          value: "x #y registry.chifor.me/strive/workflow@{d}"',  # a `#` inside quotes is not a comment
        ]
        for line in shapes:
            v = self.added(line)
            self.assertTrue(v.startswith("REFUSE "), (line, v))
            self.assertIn(f"{WORKER}:5 has no `# platform main @ sha-<40 hex>` provenance", v)
        for line in (f'web:\n  image:\n    "digest": "{d}"', f'web:\n  image: {{"digest": "{d}"}}',
                     f"web:\n  image:\n    digest : {d}"):
            v = self.added(line, VALUES, VALUES_BASE)
            self.assertTrue(v.startswith("REFUSE ") and "provenance" in v, (line, v))

    def test_every_spelling_of_a_platform_reference_without_a_digest_is_refused(self):
        shapes = [
            "          image: strive/workflow:latest",
            "          image: localhost:5000/strive/workflow:latest",
            '          image: "registry.chifor.me/strive/workflow"',
            "          image: registry.chifor.me/strive/workflow@sha512:" + "1" * 128,
            "          image: registry.chifor.me/strive/workflow@sha256:" + "A" * 64,
            "          image: registry.chifor.me/strive/workflow@sha256:" + "1" * 65,
            "          image: REGISTRY.CHIFOR.ME/strive/workflow:v2",
            '          value: "x #y registry.chifor.me/strive/workflow:latest"',
        ]
        for line in shapes:
            v = self.added(line)
            self.assertTrue(v.startswith("REFUSE "), (line, v))
            self.assertIn("without a digest", v)
        v = self.added('web:\n  image: "registry.chifor.me/strive/web:latest"', VALUES, VALUES_BASE)
        self.assertIn("without a digest", v)

    def test_verified_spellings_pass_and_unverifiable_hosts_are_refused(self):
        prov = f" # platform main @ sha-{BEFORE}"
        for line in (f'          image: "registry.chifor.me/strive/workflow@{I_BEFORE}"' + prov,
                     f"        - image: Registry.Chifor.Me/strive/workflow:v1@{I_BEFORE}" + prov,
                     f'web:\n  image: {{"digest": "{I_BEFORE}"}}' + prov):  # read as strive/web
            path, base = (VALUES, VALUES_BASE) if line.startswith("web:") else (WORKER, WORKER_BASE)
            v = self.added(line, path, base)
            self.assertTrue(v.startswith("OK "), (line, v))
        for host in ("registry.chifor.me:443", "docker.io", "192.168.0.36:5000"):
            v = self.added(f"          image: {host}/strive/workflow@{I_BEFORE}" + prov)
            self.assertTrue(v.startswith("REFUSE "), (host, v))
            self.assertIn(f"{host}/strive/workflow is not an image the hold can verify", v)
        v = self.added(f"          image: strive/workflow@{I_BEFORE}" + prov)
        self.assertIn("docker.io/strive/workflow is not an image the hold can verify", v)

    def test_comments_are_stripped_outside_quotes_only(self):
        cp = hold_mod.code_part
        self.assertEqual(cp('  image: { digest: "x" } # platform main @ sha-1'), '  image: { digest: "x" } ')
        self.assertEqual(cp('  value: "a #b" # c'), '  value: "a #b" ')
        self.assertEqual(cp("  value: 'it''s #x' # c"), "  value: 'it''s #x' ")
        self.assertEqual(cp('  value: "{\\"a\\": \\"#b\\"}" # c'), '  value: "{\\"a\\": \\"#b\\"}" ')
        self.assertEqual(cp("  note: don't # stop"), "  note: don't ")
        self.assertEqual(cp("# only a comment"), "")
        self.assertEqual(cp("  url: http://x/#frag"), "  url: http://x/#frag")

    def test_is_pin_on_the_live_line_shapes(self):
        live = [
            (VALUES, values_pin(D1, OLD)),
            (VALUES, f'    digest: "{D1}" # platform main @ sha-{OLD}'),
            (WORKER, worker_pin(D1, OLD)),
            ("deploy/components/keycloak-realm-seed/sync-job.yaml",
             f"          image: registry.chifor.me/strive/keycloak-realm-sync@{D1} # platform main @ sha-{OLD}"),
            ("deploy/components/cutover-forced-writers/job.yaml",
             f"          image: registry.chifor.me/strive/workflow@{D1}"),
        ]
        for path, line in live:
            self.assertTrue(hold_mod.is_pin(path, line), line)
        not_pins = [
            (VALUES, f"  # Previous image: {D1} (:ailab-111)"),
            (VALUES, f"# Superseded Digest: {D1}"),
            (VALUES, f"  # platform main @ sha-{OLD} — paired with the web {D1}"),
            (VALUES, f'    - {{ name: APP__AIRLOCK__WORKLOAD_IO_IMAGE, value: "registry.chifor.me/library/busybox@{D1}" }}'),
            ("deploy/components/hatchet/chart/values.yaml", f'    digest: "{D1}"'),
            ("deploy/components/objectstore/deployment.yaml", f"          image: rustfs/rustfs@{D1}"),
        ]
        for path, line in not_pins:
            self.assertFalse(hold_mod.is_pin(path, line), line)
        self.assertEqual(hold_mod.provenance(f"{values_pin(D1, OLD)} — over sha-{AFTER}"), OLD)

    def test_cli_refuses_bad_arguments(self):
        self.assertEqual(hold_mod.main(["x", "/nonexistent", "7", HEAD[:12]]), 2)
        self.assertEqual(hold_mod.main(["x", "/nonexistent", "07", HEAD]), 2)


if __name__ == "__main__":
    unittest.main()
