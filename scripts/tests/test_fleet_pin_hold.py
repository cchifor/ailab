"""scripts/fleet_pin_hold.py: the W8 fleet-pin hold (platform PCO-07 / W8-A3, ailab#2191) in the owner merge gate.

The module reads only files and asks the gate for every forge read, so these tests answer its requests from a
fake forge (the hold file on ailab main, the platform PR, its file list, raw files at a commit, and the commits
API's `sha=X&not=FROZEN` ancestry answer) until it prints a verdict. The gate's wiring is tested through the real
script in test_gitea_owner_merge.py.
"""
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
D1, D2, D3 = ("sha256:" + c * 64 for c in "123")
VALUES = "deploy/helm/values/providers/ailab.yaml"
WORKER = "deploy/components/workers/workflow-worker.yaml"
PR = 7


def values_pin(digest, sha):
    return f'  image: {{ digest: "{digest}" }} # platform main @ sha-{sha}'


def worker_pin(digest, sha):
    return f"          image: registry.chifor.me/strive/workflow@{digest} # platform main @ sha-{sha}"


def doc(*lines):
    return "\n".join(lines) + "\n"


VALUES_BASE = doc("workflow:", "  # Previous image: " + D3, values_pin(D1, OLD), "  replicas: 1")
WORKER_BASE = doc("spec:", "  containers:", worker_pin(D1, OLD), "    - name: x")


def hold(state="active", frozen=FROZEN, fleet_pin_pr=None, allow=()):
    return {"record": "ailab#2191", "state": state, "frozen_main": frozen if state == "active" else None,
            "fleet_pin_pr": fleet_pin_pr, "allow": list(allow)}


class Forge:
    """The forge as the gate's `get` sees it. A body is saved as NAME; a failure as NAME.failed (`HTTP 404`)."""

    def __init__(self, hold_doc, changes=(), ancestors=(BEFORE,), unknown=(), fail=(), head=HEAD, files=None,
                 changed_files=None, merge_base=MERGE_BASE):
        self.hold = hold_doc  # a dict, or a raw string for a malformed file
        self.changes = list(changes)  # (path, status, base text or None, head text or None, previous path)
        self.ancestors, self.unknown, self.fail = set(ancestors), set(unknown), set(fail)
        self.head, self.merge_base = head, merge_base
        self.files = files
        self.changed_files = changed_files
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
        for _ in range(8):
            out = hold_mod.step(d, pr, head)
            if not out[0].startswith(("GET ", "PAGES ")):
                self.assertEqual(len(out), 1, out)
                return out[0]
            for line in out:
                kind, name, path = line.split(" ", 2)
                body, err = forge.answer(kind, path)
                target = os.path.join(d, name + (".failed" if err else ""))
                with open(target, "w", encoding="utf-8", newline="\n") as f:
                    f.write(err if err else body)
        self.fail("no verdict after 8 passes")

    def ancestry_reads(self, forge):
        return [r for r in forge.reads if "/commits?" in r]

    # -- armed and released: no behaviour change ------------------------------------------------------------
    def test_armed_and_released_are_a_no_op(self):
        for state in ("armed", "released"):
            forge = Forge(hold(state), changes=[(WORKER, "changed", WORKER_BASE,
                                                 WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, AFTER)), "")])
            v = self.verdict(forge)
            self.assertTrue(v.startswith(f"OFF ailab#2191 is {state}"), v)
            self.assertEqual(forge.reads, [f"GET {hold_mod.HOLD_READ}"], "nothing but the hold file is read")

    def test_the_committed_hold_file_is_armed_and_valid(self):
        path = pathlib.Path(__file__).resolve().parents[1] / "owner-ops" / "w8-fleet-pin-hold.json"
        raw = path.read_bytes()
        self.assertNotIn(b"\r", raw)
        h = json.loads(raw)
        self.assertEqual(h, {"record": "ailab#2191", "state": "armed", "frozen_main": None, "fleet_pin_pr": None,
                             "allow": []})
        self.assertEqual(hold_mod.parse_hold(raw.decode("utf-8"))["state"], "armed")

    # -- active ---------------------------------------------------------------------------------------------
    def test_active_pin_from_an_ancestor_of_the_frozen_point_passes(self):
        forge = Forge(hold(), changes=[
            (VALUES, "changed", VALUES_BASE, VALUES_BASE.replace(values_pin(D1, OLD), values_pin(D2, BEFORE)), ""),
            (WORKER, "changed", WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, BEFORE)), "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK ailab#2191 is ACTIVE"), v)
        self.assertIn("2 changed fleet pin line(s), none held (2 before the frozen point)", v)
        self.assertEqual(len(self.ancestry_reads(forge)), 1, "one ancestry read per distinct commit")
        self.assertIn(f"sha={BEFORE}&not={FROZEN}", self.ancestry_reads(forge)[0])

    def test_active_pin_at_the_frozen_point_itself_passes_without_an_ancestry_read(self):
        forge = Forge(hold(), changes=[
            (WORKER, "changed", WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, FROZEN)), "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK "), v)
        self.assertIn("1 at the frozen point", v)
        self.assertEqual(self.ancestry_reads(forge), [])

    def test_active_pin_after_the_frozen_point_is_refused_with_file_line_sha_and_rule(self):
        head = VALUES_BASE.replace(values_pin(D1, OLD), values_pin(D2, AFTER))
        forge = Forge(hold(), changes=[(VALUES, "changed", VALUES_BASE, head, "")])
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
            (VALUES, "changed", VALUES_BASE, VALUES_BASE.replace(values_pin(D1, OLD), values_pin(D2, BEFORE)), ""),
            (WORKER, "changed", WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, AFTER)), "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn("1 of 2 changed fleet pin line(s) held", v)
        self.assertIn(f"{WORKER}:3 sha-{AFTER}", v)

    def test_active_allow_listed_commit_passes(self):
        allow = [{"sha": AFTER, "reason": "W7-compatible MCP system-providers fix", "approved": "2026-12-08 owner"}]
        forge = Forge(hold(allow=allow), changes=[
            (WORKER, "changed", WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, AFTER)), "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK "), v)
        self.assertIn("1 allow-listed", v)
        self.assertEqual(self.ancestry_reads(forge), [])

    def test_active_designated_fleet_pin_pr_passes_without_reading_the_pr(self):
        forge = Forge(hold(fleet_pin_pr=PR), changes=[
            (WORKER, "changed", WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, AFTER)), "")])
        v = self.verdict(forge)
        self.assertEqual(v, f"OK ailab#2191 is ACTIVE (frozen at platform main {FROZEN}): #{PR} is the designated "
                            "W8 fleet-pin PR (fleet_pin_pr)")
        self.assertEqual(forge.reads, [f"GET {hold_mod.HOLD_READ}"])

    def test_another_pr_than_the_fleet_pin_pr_is_still_held(self):
        forge = Forge(hold(fleet_pin_pr=PR + 1), changes=[
            (WORKER, "changed", WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, AFTER)), "")])
        self.assertTrue(self.verdict(forge).startswith("REFUSE "))

    def test_active_changed_pin_without_provenance_is_refused(self):
        bare = "          image: registry.chifor.me/strive/workflow@" + D2
        short = worker_pin(D2, AFTER[:8])
        for line, why in ((bare, "has no `# platform main @ sha-<40 hex>` provenance"),
                          (short, f"(sha-{AFTER[:8]} is not a full sha)")):
            forge = Forge(hold(), changes=[(WORKER, "changed", WORKER_BASE,
                                            WORKER_BASE.replace(worker_pin(D1, OLD), line), "")])
            v = self.verdict(forge)
            self.assertTrue(v.startswith("REFUSE "), v)
            self.assertIn(f"{WORKER}:3 ", v)
            self.assertIn(why, v)
            self.assertEqual(self.ancestry_reads(forge), [])

    def test_active_unchanged_pins_are_ignored(self):
        # Both pins already descend from the frozen point (as after a release): a PR that leaves them alone, edits
        # another line and moves one of them, changes no fleet pin.
        base = doc(values_pin(D1, AFTER), "  replicas: 1", "web:", values_pin(D2, AFTER))
        head = doc("web:", values_pin(D2, AFTER), values_pin(D1, AFTER), "  replicas: 2")
        forge = Forge(hold(), changes=[(VALUES, "changed", base, head, "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("OK ") and v.endswith("the PR changes no fleet pin line"), v)
        self.assertEqual(self.ancestry_reads(forge), [])

    def test_a_new_copy_of_an_existing_pin_line_is_a_change(self):
        base = doc(worker_pin(D1, AFTER))
        forge = Forge(hold(), changes=[(WORKER, "changed", base, doc(worker_pin(D1, AFTER), worker_pin(D1, AFTER)),
                                        "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn(f"{WORKER}:2 sha-{AFTER}", v)

    def test_third_party_images_comments_and_other_files_are_not_fleet_pins(self):
        rclone = "deploy/components/ci-objectstore/expiry-cronjob.yaml"
        forge = Forge(hold(), changes=[
            (rclone, "changed", doc("  image: rclone/rclone:1.75.1@" + D1), doc("  image: rclone/rclone:1.75.1@" + D2),
             ""),
            (VALUES, "changed", VALUES_BASE, VALUES_BASE.replace("  # Previous image: " + D3,
                                                                 "  # Previous image: " + D2 + " sha-" + AFTER)
             + '    - { name: APP__AIRLOCK__WORKLOAD_IO_IMAGE, value: "registry.chifor.me/library/busybox@' + D2
             + '" }\n', ""),
            ("services/airlock/config/app_templates.yaml", "changed", None, None, "")])
        v = self.verdict(forge)
        self.assertTrue(v.endswith("the PR changes no fleet pin line"), v)
        self.assertFalse([r for r in forge.reads if "app_templates" in r], "out-of-scope files are not read")

    def test_added_copied_and_moved_in_files_count_every_pin(self):
        added = "deploy/components/workers/new-worker.yaml"
        copied = "deploy/components/workers/copied-worker.yaml"
        moved = "deploy/components/workers/moved-worker.yaml"
        forge = Forge(hold(), changes=[
            (added, "added", None, doc(worker_pin(D1, BEFORE)), ""),
            (copied, "copied", None, doc(worker_pin(D1, BEFORE)), ""),
            (moved, "renamed", doc(worker_pin(D2, AFTER)), doc(worker_pin(D2, AFTER)), "deploy/elsewhere/w.yaml")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn("1 of 3 changed fleet pin line(s) held", v)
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
        forge = Forge(hold(), unknown={AFTER}, changes=[
            (WORKER, "changed", WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, AFTER)), "")])
        v = self.verdict(forge)
        self.assertTrue(v.startswith("REFUSE "), v)
        self.assertIn(f"sha-{AFTER} is not a commit of cchifor/platform", v)

    def test_a_failed_read_is_readfail(self):
        change = (WORKER, "changed", WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, AFTER)), "")
        for frag in ("/commits?", "/raw/deploy", "/pulls/7/files", "w8-fleet-pin-hold.json"):
            forge = Forge(hold(), changes=[change], fail={frag})
            v = self.verdict(forge)
            self.assertTrue(v.startswith("READFAIL "), (frag, v))
            self.assertIn("HTTP 502", v)

    def test_a_file_list_of_another_head_or_an_incomplete_one_is_refused(self):
        change = (WORKER, "changed", WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(D2, BEFORE)), "")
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
            json.dumps(dict(hold(), allow={"sha": AFTER})),
            json.dumps(dict(hold(), allow=[{"sha": AFTER, "reason": "x"}])),
            json.dumps(dict(hold(), allow=[{"sha": AFTER[:8], "reason": "x", "approved": "y"}])),
        ]
        for text in bad:
            v = self.verdict(Forge(text))
            self.assertTrue(v.startswith(f"REFUSE {hold_mod.HOLD_FILE} on ailab main is malformed"), (text, v))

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
