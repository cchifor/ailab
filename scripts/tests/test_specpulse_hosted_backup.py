"""Pins the phase 2.5 offline backup and restore mechanics (scripts/specpulse_backup, plans/2026-12-14-specpulse-hosted-phase25-backup-plan.md).

Verifier tests run on synthetic SQLite volumes; orchestration tests run the pure decision functions on cluster-state
fixtures (a stub, never a cluster); policy tests pin the pod and drill templates. Throwaway data only.
"""
import copy
import io
import json
import os
import re
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
PKG = REPO / "scripts" / "specpulse_backup"
sys.path.insert(0, str(PKG.parent))
from specpulse_backup import capture, inventory, kube, lib, passthru, stream, verify, watch  # noqa: E402

IDENTITY_SQL = """
CREATE TABLE schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT);
CREATE TABLE customers (id TEXT PRIMARY KEY NOT NULL, domain TEXT UNIQUE, label TEXT NOT NULL, created INTEGER NOT NULL);
CREATE TABLE members (subject TEXT PRIMARY KEY NOT NULL, broker_sub TEXT UNIQUE NOT NULL,
  customer TEXT NOT NULL REFERENCES customers(id), founder INTEGER NOT NULL CHECK (founder IN (0,1)),
  realm_sub TEXT, stage TEXT NOT NULL DEFAULT 'reserved', retry_after INTEGER NOT NULL DEFAULT 0,
  UNIQUE (customer, realm_sub));
CREATE UNIQUE INDEX one_founder ON members(customer) WHERE founder = 1;
CREATE TABLE tickets (digest BLOB PRIMARY KEY NOT NULL, kind TEXT NOT NULL, expires INTEGER NOT NULL, payload BLOB NOT NULL);
"""
WS1 = "sp-" + "a1" * 16
WS2 = "sp-" + "b2" * 16


def make_identity(path, customers=(WS1,), founders=True, tickets=3):
    conn = sqlite3.connect(path)
    conn.executescript(IDENTITY_SQL)
    conn.execute("INSERT INTO schema_migrations VALUES ('0001_identity','x')")
    for i, c in enumerate(customers):
        conn.execute("INSERT INTO customers VALUES (?,?,?,1)", (c, "d%d.example" % i, "L"))
        if founders:
            conn.execute("INSERT INTO members VALUES (?,?,?,1,NULL,'ready',0)", ("s%d" % i, "b%d" % i, c))
    for i in range(tickets):
        conn.execute("INSERT INTO tickets VALUES (?,?,?,?)", (bytes([i]), "k", 9, b"p"))
    conn.commit()
    conn.close()


def make_workspace(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT)")
    conn.execute("INSERT INTO schema_migrations VALUES ('0001','x')")
    conn.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO item (body) VALUES ('a'), ('b')")
    conn.commit()
    conn.close()


def baseline_of(roots, keys):
    conn = verify._open(verify._db_path(roots, verify.IDENTITY))
    try:
        expected = verify.provisioned(conn)
    finally:
        conn.close()
    return {"dbs": {k: verify.describe_db(verify._db_path(roots, k)) for k in keys}, "expected_workspaces": expected}


class Volumes(unittest.TestCase):
    """A control volume and a customers volume under a temp dir, plus helpers."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.control, self.customers = self.tmp / "control", self.tmp / "customers"
        (self.customers / "workspaces" / WS1).mkdir(parents=True)
        self.control.mkdir()
        self.roots = {"control": str(self.control), "customers": str(self.customers)}
        make_identity(self.control / "identity.db")
        make_workspace(self.customers / "workspaces" / WS1 / "app.db")
        self.keys = [verify.IDENTITY, "customers/workspaces/%s/app.db" % WS1]

    def baseline(self):
        # describe on a disposable copy, as the pod does, so the fixture never opens its own source twice
        copy_dir = pathlib.Path(tempfile.mkdtemp(prefix="sp25-disp-"))
        self.addCleanup(shutil.rmtree, copy_dir, True)
        shutil.copytree(self.tmp, copy_dir, dirs_exist_ok=True, symlinks=True)
        roots = {"control": str(copy_dir / "control"), "customers": str(copy_dir / "customers")}
        return baseline_of(roots, self.keys)

    def run_verify(self, baseline=None):
        return verify.verify(self.roots, baseline or self.baseline())

    def failed(self, results):
        return sorted(n for n, ok in results if not ok)


class VerifierTests(Volumes):
    def test_good_set_passes_every_check(self):
        res = self.run_verify()
        self.assertEqual(self.failed(res), [])
        self.assertIn("tickets-invalidated", [n for n, _ in res])

    def test_ticket_deletion_keeps_unrelated_rows(self):
        res = self.run_verify()
        self.assertEqual(self.failed(res), [])
        conn = sqlite3.connect(self.control / "identity.db")
        self.assertEqual(conn.execute("SELECT count(*) FROM tickets").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT count(*) FROM members").fetchone()[0], 1)

    def test_empty_deployment_passes(self):
        shutil.rmtree(self.customers / "workspaces" / WS1)
        for p in self.control.glob("identity.db*"):
            p.unlink()
        make_identity(self.control / "identity.db", customers=())
        self.keys = [verify.IDENTITY]
        self.assertEqual(self.failed(self.run_verify()), [])

    def test_wal_only_row_is_recovered(self):
        src = self.tmp / "walsrc.db"
        conn = sqlite3.connect(src)
        conn.executescript(IDENTITY_SQL)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO customers VALUES (?, 'w.example','L',1)", (WS1,))
        conn.execute("INSERT INTO members VALUES ('s','b',?,1,NULL,'reserved',0)", (WS1,))
        conn.commit()
        self.assertTrue(os.path.getsize(str(src) + "-wal") > 0)
        for p in self.control.glob("identity.db*"):
            p.unlink()
        shutil.copy(src, self.control / "identity.db")            # the live-style copy: db plus WAL, no checkpoint
        shutil.copy(str(src) + "-wal", self.control / "identity.db-wal")
        conn.close()
        self.keys = [verify.IDENTITY]
        shutil.rmtree(self.customers / "workspaces" / WS1)
        (self.customers / "workspaces").mkdir(exist_ok=True)
        # a disposable copy of exactly what the volume holds, WAL included
        disp = self.tmp / "disp"
        disp.mkdir()
        for p in self.control.glob("identity.db*"):
            shutil.copy(p, disp / p.name)
        base = {"dbs": {verify.IDENTITY: verify.describe_db(disp / "identity.db")}, "expected_workspaces": []}
        self.assertEqual(base["dbs"][verify.IDENTITY]["counts"]["customers"], 1)
        self.assertEqual(self.failed(self.run_verify(base)), [])

    def test_hot_rollback_journal_is_rolled_back(self):
        src = self.tmp / "hot.db"
        conn = sqlite3.connect(src, isolation_level=None)
        conn.executescript(IDENTITY_SQL)
        conn.execute("INSERT INTO schema_migrations VALUES ('0001_identity','x')")
        for i in range(400):
            conn.execute("INSERT INTO tickets VALUES (?,?,?,?)", (b"k%d" % i, "k", 1, b"x" * 800))
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN")
        conn.execute("UPDATE tickets SET payload=?", (b"y" * 800,))   # spills to the file with a hot journal
        self.assertTrue(os.path.exists(str(src) + "-journal"))
        for p in self.control.glob("identity.db*"):
            p.unlink()
        shutil.copy(src, self.control / "identity.db")
        shutil.copy(str(src) + "-journal", self.control / "identity.db-journal")
        conn.close()
        shutil.rmtree(self.customers / "workspaces" / WS1)
        (self.customers / "workspaces").mkdir(exist_ok=True)
        self.keys = [verify.IDENTITY]
        disp = self.tmp / "disp"
        disp.mkdir()
        for p in self.control.glob("identity.db*"):
            shutil.copy(p, disp / p.name)
        base = {"dbs": {verify.IDENTITY: verify.describe_db(disp / "identity.db")}, "expected_workspaces": []}
        self.assertEqual(base["dbs"][verify.IDENTITY]["counts"]["tickets"], 400)
        self.assertEqual(self.failed(self.run_verify(base)), [])

    def test_a_provisioned_workspace_missing_is_a_failure_not_a_vanished_check(self):
        base = self.baseline()
        self.assertEqual(base["expected_workspaces"], [WS1])
        shutil.rmtree(self.customers / "workspaces" / WS1)
        (self.customers / "workspaces").mkdir(exist_ok=True)
        failed = self.failed(self.run_verify(base))
        self.assertIn("expected-workspaces-present", failed)

    def test_mount_flags_read_the_effective_options(self):
        from specpulse_backup import podjob
        mi = self.tmp / "mountinfo"
        mi.write_text("30 1 0:10 / /control ro,relatime shared:1 - ext4 /dev/x ro,errors=remount-ro\n"
                      "31 1 0:11 / /data rw,relatime shared:2 - ext4 /dev/y rw\n"
                      "32 1 0:12 / /mixed ro,relatime shared:3 - ext4 /dev/z rw\n")
        self.assertEqual(podjob.mount_flags("/control", str(mi)), {"ro": True})
        self.assertEqual(podjob.mount_flags("/data", str(mi)), {"ro": False})
        self.assertEqual(podjob.mount_flags("/mixed", str(mi)), {"ro": True})  # the per-mount flag alone is enough
        self.assertIsNone(podjob.mount_flags("/nowhere", str(mi)))

    def test_corrupt_page_fails(self):
        base = self.baseline()
        with open(self.customers / "workspaces" / WS1 / "app.db", "r+b") as f:
            f.seek(4096)
            f.write(b"\xff" * 2000)
        failed = self.failed(self.run_verify(base))
        self.assertTrue(any(n.endswith(":workspace#0") for n in failed), failed)

    def test_foreign_key_violation_fails(self):
        conn = sqlite3.connect(self.control / "identity.db")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("INSERT INTO members VALUES ('z','bz','sp-gone',0,NULL,'ready',0)")
        conn.commit()
        conn.close()
        self.assertIn("foreign-keys:identity", self.failed(self.run_verify()))

    def test_two_founders_and_zero_founders_fail(self):
        conn = sqlite3.connect(self.control / "identity.db")
        conn.execute("DROP INDEX one_founder")
        conn.execute("INSERT INTO members VALUES ('s2','b2',?,1,NULL,'ready',0)", (WS1,))
        conn.commit()
        conn.close()
        self.assertIn("one-founder-per-customer", self.failed(self.run_verify()))
        conn = sqlite3.connect(self.control / "identity.db")
        conn.execute("DELETE FROM members")
        conn.commit()
        conn.close()
        self.assertIn("one-founder-per-customer", self.failed(self.run_verify()))

    def test_orphan_workspace_fails(self):
        base = self.baseline()
        (self.customers / "workspaces" / WS2).mkdir()
        make_workspace(self.customers / "workspaces" / WS2 / "app.db")
        failed = self.failed(self.run_verify(base))
        self.assertIn("no-unexpected-workspace", failed)

    def test_workspace_without_customer_row_fails(self):
        conn = sqlite3.connect(self.control / "identity.db")
        conn.execute("DELETE FROM members")
        conn.execute("DELETE FROM customers")
        conn.commit()
        conn.close()
        self.assertIn("workspaces-match-customers", self.failed(self.run_verify()))

    def test_empty_and_missing_databases_fail(self):
        base = self.baseline()
        ws = self.customers / "workspaces" / WS1 / "app.db"
        ws.write_bytes(b"")
        self.assertIn("databases-non-empty", self.failed(self.run_verify(base)))
        ws.unlink()
        self.assertIn("db-and-sidecars-regular-unaliased", self.failed(self.run_verify(base)))

    def test_symlinked_database_and_linked_sidecar_fail_without_opening(self):
        base = self.baseline()
        ws = self.customers / "workspaces" / WS1 / "app.db"
        real = self.tmp / "elsewhere.db"
        shutil.copy(ws, real)
        ws.unlink()
        os.symlink(real, ws)
        self.assertIn("db-and-sidecars-regular-unaliased", self.failed(self.run_verify(base)))
        ws.unlink()
        shutil.copy(real, ws)
        os.symlink(self.tmp / "target-wal", str(ws) + "-wal")
        res = self.run_verify(base)
        self.assertIn("db-and-sidecars-regular-unaliased", self.failed(res))
        self.assertFalse(any(n.startswith("integrity:") for n, _ in res), "nothing may open after an alias")

    def test_hard_link_alias_fails(self):
        base = self.baseline()
        ws = self.customers / "workspaces" / WS1 / "app.db"
        os.link(ws, self.tmp / "alias.db")
        self.assertIn("db-and-sidecars-regular-unaliased", self.failed(self.run_verify(base)))

    def test_migration_and_contents_mismatch_fail(self):
        base = self.baseline()
        base["dbs"][self.keys[1]]["migrations"] = ["0002"]
        self.assertIn("schema-and-contents:workspace#0", self.failed(self.run_verify(base)))
        base = self.baseline()
        base["dbs"][verify.IDENTITY]["counts"]["customers"] += 1
        self.assertIn("schema-and-contents:identity", self.failed(self.run_verify(base)))

    def test_output_never_carries_workspace_ids(self):
        for name, _ in self.run_verify():
            self.assertNotIn(WS1, name)


class InventoryTests(Volumes):
    def test_inventory_roundtrip_and_mismatch_codes_hide_names(self):
        (self.customers / "lost+found").mkdir()
        (self.customers / "lost+found" / "x").write_text("root")
        os.symlink("workspaces", self.customers / "ln")
        cap = inventory.inventory(self.customers)
        self.assertFalse(any(e["p"].startswith("lost+found") for e in cap))
        self.assertEqual(lib.compare_inventory(cap, inventory.inventory(self.customers)), [])
        (self.customers / "workspaces" / WS1 / "extra").write_text("x")
        bad = lib.compare_inventory(cap, inventory.inventory(self.customers))
        self.assertEqual(bad, ["extra:1"])
        os.truncate(self.customers / "workspaces" / WS1 / "app.db", 10)
        self.assertIn("mismatch:1", lib.compare_inventory(cap, inventory.inventory(self.customers)))

    def test_directory_size_is_not_compared(self):
        cap = inventory.inventory(self.customers)
        for e in cap:
            if e["t"] == "d":
                self.assertNotIn("s", e)


class PassthruTests(unittest.TestCase):
    def run_pt(self, data, fail_after=None):
        out, err = io.BytesIO(), io.BytesIO()

        class Dst:
            written = 0

            def write(self, b):
                if fail_after is not None and self.written + len(b) > fail_after:
                    raise OSError("closed")
                self.written += len(b)
                out.write(b)

            def flush(self):
                pass

        rc = passthru.run(io.BytesIO(data), Dst(), err)
        return rc, out.getvalue(), err.getvalue()

    def test_forwards_same_bytes_and_frames_digest_and_count(self):
        import hashlib
        data = os.urandom(3 * (1 << 20) + 17)
        rc, out, err = self.run_pt(data)
        self.assertEqual((rc, out), (0, data))
        self.assertEqual(passthru.parse_frame(err), (hashlib.sha256(data).hexdigest(), len(data)))

    def test_write_failure_exits_nonzero_without_frame(self):
        rc, _, err = self.run_pt(b"x" * 100, fail_after=10)
        self.assertEqual((rc, passthru.parse_frame(err)), (2, None))

    def test_cut_stream_is_detected_by_the_workstation_comparison(self):
        import hashlib
        full = b"abc" * 1000
        frame = (hashlib.sha256(full).hexdigest(), len(full))
        cut = full[:2000]
        bad = lib.verify_stream(frame, hashlib.sha256(cut).hexdigest(), len(cut), 0)
        self.assertEqual(sorted(bad), ["byte-count", "sha256"])
        self.assertEqual(lib.verify_stream(None, "0" * 64, 0, 0), ["no-frame"])
        self.assertIn("remote-status", lib.verify_stream(frame, frame[0], frame[1], 137))
        self.assertEqual(lib.verify_stream(frame, frame[0], frame[1], 0), [])

    def test_frame_parser_ignores_noise(self):
        self.assertIsNone(passthru.parse_frame(b"SPDIGEST zz 5\nwarning\n"))
        good = b"%s\n" % (b"SPDIGEST " + b"a" * 64 + b" 7")
        self.assertEqual(passthru.parse_frame(b"noise\n" + good), ("a" * 64, 7))


PUB = "age1" + "q" * 58
PUB2 = "age1" + "p" * 58
def good_manifest():
    sha = "2" * 40
    art = {"bytes": 10, "sha256": "a" * 64, "plain_bytes": 8, "plain_sha256": "b" * 64}
    img = "reg/x@sha256:" + "c" * 64
    return {"stamp": "20261214T101500Z", "recipient": "age1" + "q" * 58,
            "artifacts": {n: dict(art) for n in ("pg.age", "control.age", "customers.age")},
            "cnpg_image": img, "app_image": img, "keycloak_image": img,
            "inventory": {"control": [], "customers": []}, "dbs": {}, "expected_workspaces": [],
            "pg": {"realms": [], "clients": [], "redirects": [], "brokers": [], "counts": []}, "baseline": {"cluster": "cid"},
            "sops": {n: "%s:%s" % (sha, "3" * 40) for n in ("keys", "install", "google")}}


REVS = {ks: "main@sha1:%040d" % i for i, ks in enumerate(lib.FLUX_KUSTOMIZATIONS)}
CLAIMS_B = {"control": {"pvc_uid": "pvc-c", "pv": "pv-c", "pv_uid": "pvu-c"}, "customers": {"pvc_uid": "pvc-d", "pv": "pv-d", "pv_uid": "pvu-d"}}
BASE = {"installer_job": "install-r1", "installer_job_uid": "job-uid", "installer_pod_uids": ["u-inst"], "cluster": "cid",
        "cluster_uid": "cl-uid", "claims": CLAIMS_B,
        "pg_uids": {"sp-identity-pg-1": "u-pg1", "sp-identity-pg-2": "u-pg2"}}
PGLAB = {"cnpg.io/cluster": "sp-identity-pg"}
PGOWN = [("Cluster", "sp-identity-pg", "cl-uid")]


def good_snap():
    return {
        "context": "admin@ai", "cluster_id": "cid",
        "deployments": {"specpulse-hosted": 0, "identity": 0},
        "flux": dict(REVS),
        "pods": [
            {"uid": "u-pg1", "name": "sp-identity-pg-1", "phase": "Running", "labels": PGLAB, "claims": [], "job": None, "owner_refs": PGOWN},
            {"uid": "u-pg2", "name": "sp-identity-pg-2", "phase": "Running", "labels": PGLAB, "claims": [], "job": None, "owner_refs": PGOWN},
            {"uid": "u-inst", "name": "install-r1-x", "phase": "Succeeded", "labels": {}, "claims": [], "job": "install-r1",
             "owner_refs": [("Job", "install-r1", "job-uid")]},
        ],
        "attachments": [],
        "claims": {n: dict(c, phase="Bound", claim_ref_uid=c["pvc_uid"]) for n, c in CLAIMS_B.items()},
        "cluster": {"uid": "cl-uid", "current": "sp-identity-pg-1", "target": "sp-identity-pg-1"},
        "primary": {"current": "sp-identity-pg-1", "target": "sp-identity-pg-1", "uid": "u-pg1", "in_recovery": False},
        "sessions": 0, "job": {"uid": "job-uid", "complete": True},
    }


def with_copy_pod(snap, node="n1"):
    snap = copy.deepcopy(snap)
    snap["pods"].append({"uid": "u-copy", "name": "sp-backup-copy", "phase": "Running", "node": node,
                         "labels": dict(lib.COPY_LABEL), "claims": ["control", "customers"], "job": None, "owner_refs": []})
    snap["attachments"] = [{"pv": "pv-c", "node": node, "attached": True, "terminating": False},
                           {"pv": "pv-d", "node": node, "attached": True, "terminating": False}]
    return snap


RUN = {"copy_pod_uid": "u-copy", "copy_node": "n1", "pg_uid": "u-pg1"}


class LibTests(unittest.TestCase):
    def test_stamp_format(self):
        self.assertEqual(lib.validate_stamp("20261214T101500Z"), "20261214T101500Z")
        for bad in ("../x", "2026-12-14", "20261214T101500", "20261214T101500Z/..", "", None):
            with self.assertRaises(lib.Refusal):
                lib.validate_stamp(bad)

    def test_exactly_one_confirmed_recipient(self):
        self.assertEqual(lib.check_recipients("# k\n%s\n" % PUB, PUB), PUB)
        cases = {"": "no-recipient", "# only\n": "no-recipient", "%s\n%s\n" % (PUB, PUB): "recipient-count",
                 "%s\n%s\n" % (PUB, PUB2): "recipient-count", PUB2 + "\n": "recipient-mismatch",
                 "notakey\n": "recipient-malformed"}
        for text, code in cases.items():
            with self.assertRaises(lib.Refusal, msg=text) as cm:
                lib.check_recipients(text, PUB)
            self.assertEqual(str(cm.exception), code)
        with self.assertRaises(lib.Refusal):
            lib.check_recipients(PUB + "\n", "")  # no independently confirmed key: fail closed

    def test_outage_clock(self):
        self.assertEqual(lib.capture_allowance(0, 0), 90 * 60 - 15 * 60)
        self.assertEqual(lib.capture_allowance(0, 30 * 60), 45 * 60)
        with self.assertRaises(lib.Refusal):
            lib.capture_allowance(0, 56 * 60)  # 90 - 56 - 15 = 19 min < 20

    def test_installer_job_resolved_from_the_applied_revision(self):
        docs = [{"kind": "ConfigMap", "metadata": {"name": "x"}}, {"kind": "Job", "metadata": {"name": "install-r2"}}]
        self.assertEqual(lib.installer_job_name(docs), "install-r2")
        with self.assertRaises(lib.Refusal):
            lib.installer_job_name(docs[:1])
        with self.assertRaises(lib.Refusal):
            lib.installer_job_name(docs + [{"kind": "Job", "metadata": {"name": "install-r3"}}])

    def test_stop_commits_are_derived_never_observed(self):
        f1, f2 = lib.STOP_FILES
        sha1, sha2, base_sha = "1" * 40, "2" * 40, "0" * 40
        raw = lambda f, mode="100644", st="M": ":%s %s %s %s %s\t%s\n" % (mode, mode, "a" * 40, "b" * 40, st, f)  # noqa: E731
        patch = lambda f, a="1", b="0": "--- a/%s\n+++ b/%s\n@@ -1 +1 @@\n-  replicas: %s\n+  replicas: %s\n" % (f, f, a, b)  # noqa: E731
        d = lambda f, **kw: raw(f) + lib.PATCH_MARK + patch(f, **kw)  # noqa: E731
        base = {"revisions": {ks: "main@sha1:" + base_sha for ks in lib.FLUX_KUSTOMIZATIONS}}
        codes, derived = lib.derive_stopped(base, sha1, sha2, d(f1), d(f2))
        self.assertEqual((codes, set(derived.values())), ([], {"main@sha1:" + sha2}))
        self.assertIn("first-stop-not-app-replicas-only", lib.derive_stopped(base, sha1, sha2, d(f2), d(f2))[0])
        self.assertIn("first-stop-not-app-replicas-only", lib.derive_stopped(base, sha1, sha2, d(f1) + "+  image: x\n", d(f2))[0])
        self.assertIn("second-stop-not-keycloak-replicas-only", lib.derive_stopped(base, sha1, sha2, d(f1), d(f2, a="1", b="2"))[0])
        self.assertIn("stop-shas", lib.derive_stopped(base, sha1, sha1, d(f1), d(f2))[0])
        self.assertIn("baseline-revisions-unusable", lib.derive_stopped({"revisions": {}}, sha1, sha2, d(f1), d(f2))[0])
        # the WHOLE tree is considered: an unrelated Flux Kustomization edit, a rename-only or mode-only or binary change
        other = raw("kubernetes/apps/clusters/ai/specpulse-hosted.yaml")
        self.assertIn("first-stop-not-app-replicas-only", lib.derive_stopped(base, sha1, sha2, raw(f1) + other + lib.PATCH_MARK + patch(f1), d(f2))[0])
        rename = ":100644 100644 %s %s R100\t%s\n" % ("a" * 40, "b" * 40, f1)
        self.assertIn("first-stop-not-app-replicas-only", lib.derive_stopped(base, sha1, sha2, rename + lib.PATCH_MARK + patch(f1), d(f2))[0])
        modechg = ":100644 100755 %s %s M\t%s\n" % ("a" * 40, "b" * 40, f1)
        self.assertIn("first-stop-not-app-replicas-only", lib.derive_stopped(base, sha1, sha2, modechg + lib.PATCH_MARK + patch(f1), d(f2))[0])
        self.assertIn("first-stop-not-app-replicas-only", lib.derive_stopped(base, sha1, sha2, raw(f1) + lib.PATCH_MARK + "Binary files a/x and b/x differ\n", d(f2))[0])

    def test_sops_revisions_come_from_the_applied_layers(self):
        applied = {ks: "main@sha1:" + str(i) * 40 for i, ks in enumerate(lib.FLUX_KUSTOMIZATIONS)}
        got = lib.sops_revisions(applied)
        self.assertEqual(set(got), {"keys", "install", "google"})
        self.assertEqual(got["google"][0], "2" * 40)
        with self.assertRaises(lib.Refusal):
            lib.sops_revisions({})

    def test_required_keycloak_facts_are_enforced_independently(self):
        good = {"realms": ["master", "sp-login"], "clients": ["master/sp-provision", "sp-login/sp-login"],
                "redirects": ["sp-login/sp-login " + lib.CALLBACK], "brokers": ["sp-login/google google true"]}
        self.assertEqual(lib.check_pg_facts(good), [])
        cases = {"required-realm-missing": dict(good, realms=["master"]),
                 "sp-provision-missing": dict(good, clients=["sp-login/sp-login"]),
                 "sp-install-present": dict(good, clients=good["clients"] + ["master/sp-install"]),
                 "callback-list": dict(good, redirects=["sp-login/sp-login https://evil.example/cb"]),
                 "google-broker-not-enabled": dict(good, brokers=["sp-login/google google false"]),
                 "google-broker-wrong-provider": dict(good, brokers=["sp-login/google oidc true"])}  # another provider, same alias
        for code, facts in cases.items():
            self.assertIn(code, lib.check_pg_facts(facts), code)
        self.assertIn("callback-list", lib.check_pg_facts(dict(good, redirects=good["redirects"] + ["sp-login/sp-login https://x/y"])))

    def test_sops_records_are_exactly_three_valid_and_at_the_stopped_revision(self):
        sha = "2" * 40
        good = {n: "%s:%s" % (sha, "3" * 40) for n in ("keys", "install", "google")}
        self.assertEqual(lib.check_sops_records(good, sha), [])
        self.assertEqual(lib.check_sops_records({k: v for k, v in good.items() if k != "google"}, sha), ["sops-records-not-exactly-three"])
        self.assertEqual(lib.check_sops_records(dict(good, extra=good["keys"]), sha), ["sops-records-not-exactly-three"])
        self.assertEqual(lib.check_sops_records(dict(good, google="1" * 40 + ":" + "3" * 40), sha), ["sops-record-not-at-stopped-revision:google"])
        self.assertEqual(lib.check_sops_records(dict(good, google="short"), sha), ["sops-record-malformed:google"])

    def test_manifest_schema_is_complete_before_any_field_is_used(self):
        m = good_manifest()
        self.assertEqual(lib.validate_manifest(m), [])
        for mutate, code in ((lambda x: x.pop("sops"), "manifest-sops"), (lambda x: x["artifacts"].pop("pg.age"), "manifest-artifacts"),
                             (lambda x: x.update(app_image="evil:latest"), "manifest-image:app_image"),
                             (lambda x: x["sops"].pop("google"), "manifest-sops"), (lambda x: x.update(stamp="x"), "manifest-stamp"),
                             (lambda x: x["artifacts"]["pg.age"].update(sha256="zz"), "manifest-artifact-record"),
                             (lambda x: x.update(inventory={"control": []}), "manifest-inventory")):
            bad = copy.deepcopy(m)
            mutate(bad)
            self.assertIn(code, lib.validate_manifest(bad), code)
        self.assertEqual(lib.validate_manifest([]), ["manifest-not-an-object"])

    def test_kubeconfig_must_be_https_with_verification_on(self):
        ok = {"clusters": [{"cluster": {"server": "https://10.0.0.1:6443"}}]}
        self.assertEqual(lib.check_kubeconfig(ok), [])
        self.assertIn("kubeconfig-tls-verification-disabled", lib.check_kubeconfig(
            {"clusters": [{"cluster": {"server": "https://x", "insecure-skip-tls-verify": True}}]}))
        self.assertIn("kubeconfig-not-https", lib.check_kubeconfig({"clusters": [{"cluster": {"server": "http://x"}}]}))
        self.assertEqual(lib.check_kubeconfig({}), ["kubeconfig-unreadable"])

    def test_readback_must_be_one_complete_generation_and_token_scope_is_exact(self):
        full = ["manifest.age", "pg.age", "control.age", "customers.age", "COMPLETE"]
        self.assertEqual(lib.check_readback_listing(full), [])
        self.assertIn("readback-no-marker", lib.check_readback_listing(full[:-1]))
        self.assertIn("readback-missing-object", lib.check_readback_listing(full[1:]))
        self.assertIn("readback-unexpected-object", lib.check_readback_listing(full + ["x"]))
        self.assertEqual(lib.check_access_answers("yes", "no"), [])
        for drill, live in (("no", "no"), ("yes", "yes"), ("", ""), ("yes", "Warning: no")):
            self.assertTrue(lib.check_access_answers(drill, live), (drill, live))

    def test_the_committed_recipient_file_state(self):
        self.assertEqual(lib.recipients_file_state(None), [])
        self.assertEqual(lib.recipients_file_state("# note\n%s\n" % PUB), [])
        self.assertEqual(lib.recipients_file_state("%s\n%s\n" % (PUB, PUB2)), ["recipient-count"])
        self.assertEqual(lib.recipients_file_state("junk\n"), ["recipient-malformed"])

    def test_good_snapshots_pass_before_and_during_the_copy(self):
        self.assertEqual(lib.check_quiesced(good_snap(), BASE, None, REVS), [])
        self.assertEqual(lib.check_quiesced(with_copy_pod(good_snap()), BASE, RUN, REVS), [])

    def test_every_layer_but_the_dump_s_the_registry_copy_s_and_the_data_server_s_must_be_at_the_stop_commit(self):
        path = REPO / "kubernetes/apps/clusters/ai/specpulse-hosted.yaml"
        layers = {d["metadata"]["name"] for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d}
        beside = {"specpulse-hosted-identity-dump", "specpulse-hosted-registry-copy", "specpulse-hosted-data"}
        self.assertEqual(layers - set(lib.FLUX_KUSTOMIZATIONS), beside)
        self.assertEqual(set(lib.FLUX_KUSTOMIZATIONS) - layers, set())
        snap = good_snap()
        snap["flux"].update({name: "main@sha1:" + "f" * 40 for name in beside})  # stuck at another commit
        self.assertEqual(lib.check_quiesced(snap, BASE, None, REVS), [])
        snap["flux"]["specpulse-hosted-app"] = "main@sha1:" + "f" * 40
        self.assertEqual(lib.check_quiesced(snap, BASE, None, REVS), ["revision-drift:specpulse-hosted-app"])

    def test_completed_installer_of_a_later_revision_is_allowed_only_by_name_and_uid(self):
        snap = good_snap()
        snap["pods"][2]["job"] = "install-r2"
        snap["pods"][2]["owner_refs"] = [("Job", "install-r2", "job-uid")]
        self.assertIn("unexpected-pod", lib.check_quiesced(snap, BASE, None, REVS))
        self.assertEqual(lib.check_quiesced(snap, dict(BASE, installer_job="install-r2"), None, REVS), [])
        snap["pods"][2]["uid"] = "u-impostor"  # same job name, a pod the baseline never saw
        self.assertIn("unexpected-pod", lib.check_quiesced(snap, dict(BASE, installer_job="install-r2"), None, REVS))

    # The nightly dump's pods (specpulse-hosted/identity-dump/pg-dump-cronjob.yaml): which may stand beside a capture.
    def with_dump_pod(self, owner, phase="Running", claims=("sp-identity-pg-dumps",)):
        snap = good_snap()
        snap["pods"].append({"uid": "u-dump", "name": "x", "phase": phase, "labels": {}, "job": None,
                             "claims": list(claims), "owner_refs": [owner] if owner else []})
        return lib.check_quiesced(snap, BASE, None, REVS)

    HOLDER = ("ReplicaSet", "sp-identity-pg-dumps-holder-7c9f", "rs")
    DUMPS = (("Job", "sp-identity-pg-dump-29420100", "j"), ("Job", "sp-identity-pg-dump-hand-20261225223000", "j"))

    def test_the_holder_of_the_dumps_volume_is_allowed(self):
        self.assertEqual(self.with_dump_pod(self.HOLDER), [])

    def test_the_pod_of_an_ended_dump_job_is_allowed(self):
        for owner in self.DUMPS:
            for phase in ("Succeeded", "Failed"):
                self.assertEqual(self.with_dump_pod(owner, phase), [], (owner, phase))

    def test_the_pod_of_a_running_dump_job_is_refused(self):
        for owner in self.DUMPS:
            for phase in ("Pending", "Running", "Unknown"):
                self.assertEqual(self.with_dump_pod(owner, phase), ["unexpected-pod"], (owner, phase))

    def test_a_dump_pod_with_a_second_claim_is_refused(self):
        for owner, phase in ((self.HOLDER, "Running"), (self.DUMPS[0], "Succeeded")):
            self.assertEqual(self.with_dump_pod(owner, phase, ("sp-identity-pg-dumps", "other")),
                             ["unexpected-pod"], owner)
            self.assertEqual(self.with_dump_pod(owner, phase, ("sp-identity-pg-dumps", "control")),
                             ["unexpected-pod", "writer-names-claim"], owner)

    def test_a_pod_that_only_looks_like_the_dump_s_is_refused(self):
        for owner in (None, ("ReplicaSet", "identity-7c9f", "rs"), ("Job", "other-1", "j"),
                      ("Job", "sp-identity-pg-open-20261225223000", "j")):  # the drill opens dumps, and can write
            self.assertEqual(self.with_dump_pod(owner, "Succeeded"), ["unexpected-pod"], owner)
        self.assertEqual(self.with_dump_pod(self.HOLDER, claims=()), ["unexpected-pod"])

    # The nightly copy of the registry (specpulse-hosted/registry-copy/cronjob.yaml): its pod names `control`, read-only.
    def with_registry_pod(self, owner, phase="Running", claims=("control", "sp-registry-copies")):
        snap = good_snap()
        snap["pods"].append({"uid": "u-registry", "name": "x", "phase": phase, "labels": {}, "job": None,
                             "claims": list(claims), "owner_refs": [owner] if owner else []})
        return lib.check_quiesced(snap, BASE, None, REVS)

    COPIES_HOLDER = ("ReplicaSet", "sp-registry-copies-holder-7c9f", "rs")
    COPIES = (("Job", "sp-registry-copy-29420115", "j"), ("Job", "sp-registry-copy-hand-20261228231500", "j"))

    def test_the_holder_of_the_registry_s_copies_and_an_ended_copy_are_allowed(self):
        self.assertEqual(self.with_registry_pod(self.COPIES_HOLDER, claims=("sp-registry-copies",)), [])
        for owner in self.COPIES:
            for phase in ("Succeeded", "Failed"):
                self.assertEqual(self.with_registry_pod(owner, phase), [], (owner, phase))
                self.assertEqual(self.with_registry_pod(owner, phase, ("sp-registry-copies", "control")), [], owner)

    def test_a_registry_copy_that_runs_or_waits_is_refused(self):
        for owner in self.COPIES:
            for phase in ("Pending", "Running", "Unknown"):  # it reads the registry, and holds `control` to its node
                self.assertEqual(self.with_registry_pod(owner, phase), ["unexpected-pod", "writer-names-claim"],
                                 (owner, phase))

    def test_a_pod_that_only_looks_like_the_registry_copy_s_is_refused(self):
        both = ["unexpected-pod", "writer-names-claim"]
        for owner in (None, ("ReplicaSet", "sp-registry-copies-holder-7c9f", "rs"), ("Job", "other-1", "j"),
                      ("Job", "sp-registry-copy", "j"), ("CronJob", "sp-registry-copy-29420115", "j"),
                      ("Job", "sp-identity-pg-dump-29420100", "j")):
            self.assertEqual(self.with_registry_pod(owner, "Succeeded"), both, owner)  # a holder never names `control`
        ended = self.COPIES[0]
        self.assertEqual(self.with_registry_pod(ended, "Succeeded", ("sp-registry-copies",)), ["unexpected-pod"])
        self.assertEqual(self.with_registry_pod(ended, "Succeeded", ("control",)), both)
        self.assertEqual(self.with_registry_pod(ended, "Succeeded", ("control", "customers", "sp-registry-copies")), both)
        self.assertEqual(self.with_registry_pod(ended, "Succeeded", ("customers", "sp-registry-copies")), both)
        self.assertEqual(self.with_registry_pod(self.COPIES_HOLDER, claims=("sp-registry-copies", "other")),
                         ["unexpected-pod"])
        # Not on the dumps' volumes, and the dumps' pods not on this one.
        self.assertEqual(self.with_dump_pod(self.COPIES_HOLDER), ["unexpected-pod"])
        self.assertEqual(self.with_registry_pod(self.HOLDER, claims=("sp-registry-copies",)), ["unexpected-pod"])

    # The PostgreSQL server for the workspace's data (specpulse-hosted/data): nothing uses it, so it may stand beside.
    def with_data_pod(self, owner, phase="Running", claims=("sp-data-pg-dumps",), name="x"):
        snap = good_snap()
        snap["pods"].append({"uid": "u-data", "name": name, "phase": phase, "labels": {}, "job": None,
                             "claims": list(claims), "owner_refs": [owner]})
        return lib.check_quiesced(snap, BASE, None, REVS)

    def test_the_data_server_its_holder_and_its_ended_dumps_are_allowed(self):
        self.assertEqual(self.with_data_pod(("Cluster", "sp-data-pg", "c"), claims=("sp-data-pg-1",),
                                            name="sp-data-pg-1"), [])
        self.assertEqual(self.with_data_pod(("ReplicaSet", "sp-data-pg-dumps-holder-7c9f", "rs")), [])
        for job in ("sp-data-pg-dump-29420100", "sp-data-pg-dump-hand-20261225223000"):
            for phase, codes in (("Succeeded", []), ("Failed", []), ("Pending", ["unexpected-pod"]),
                                 ("Running", ["unexpected-pod"])):
                self.assertEqual(self.with_data_pod(("Job", job, "j"), phase), codes, (job, phase))

    def test_the_ended_pod_of_the_staged_restore_is_allowed_and_a_running_one_is_not(self):
        """Its Job has no TTL: it stays until the pull request that ends the restore, so a set may be taken meanwhile."""
        docs = yaml.safe_load_all((REPO / "kubernetes/apps/specpulse-hosted/data/pg-restore-job.yaml").read_text(encoding="utf-8"))
        job = next(d for d in docs if d["kind"] == "Job")
        claims = tuple(v["persistentVolumeClaim"]["claimName"] for v in job["spec"]["template"]["spec"]["volumes"])
        for name in (job["metadata"]["name"], "sp-data-pg-restore-r12"):  # the one in Git, and a later restore's
            for phase, codes in (("Succeeded", []), ("Failed", []), ("Pending", ["unexpected-pod"]),
                                 ("Running", ["unexpected-pod"]), ("Unknown", ["unexpected-pod"])):
                self.assertEqual(self.with_data_pod(("Job", name, "j"), phase, claims), codes, (name, phase))
        for name in ("sp-data-pg-restore", "sp-data-pg-restore-r", "sp-data-pg-restore-1", "sp-data-pg-restore-r1-x",
                     "x-sp-data-pg-restore-r1", "sp-identity-pg-restore-r1"):
            self.assertEqual(self.with_data_pod(("Job", name, "j"), "Succeeded"), ["unexpected-pod"], name)
        ended = ("Job", "sp-data-pg-restore-r1", "j")
        self.assertEqual(self.with_data_pod(("CronJob", "sp-data-pg-restore-r1", "j"), "Succeeded"), ["unexpected-pod"])
        self.assertEqual(self.with_data_pod(ended, "Succeeded", ("sp-data-pg-dumps", "other")), ["unexpected-pod"])
        self.assertEqual(self.with_data_pod(ended, "Succeeded", ("sp-data-pg-1",)), ["unexpected-pod"])
        self.assertEqual(self.with_data_pod(ended, "Succeeded", ("sp-data-pg-dumps", "customers")),
                         ["unexpected-pod", "writer-names-claim"])
        self.assertEqual(self.with_dump_pod(ended, "Succeeded"), ["unexpected-pod"])  # not on the identity dumps' volume

    def test_a_pod_that_only_looks_like_the_data_server_s_is_refused(self):
        server = {"claims": ("sp-data-pg-1",), "name": "sp-data-pg-1"}
        for owner, change in ((("ReplicaSet", "sp-data-pg", "rs"), server), (("Cluster", "other", "c"), server),
                              (("Cluster", "sp-data-pg", "c"), dict(server, name="x")),
                              (("Cluster", "sp-data-pg", "c"), dict(server, claims=("sp-data-pg-1", "other"))),
                              (("Cluster", "sp-data-pg", "c"), {}),
                              (("ReplicaSet", "sp-data-pg-dumps-holder-7c9f", "rs"), {"claims": ("other",)}),
                              (("Job", "sp-data-pg-other-1", "j"), {"phase": "Succeeded"})):
            self.assertEqual(self.with_data_pod(owner, **change), ["unexpected-pod"], (owner, change))
        self.assertEqual(self.with_data_pod(("Cluster", "sp-data-pg", "c"), claims=("customers",), name="sp-data-pg-1"),
                         ["unexpected-pod", "writer-names-claim"])

    def test_each_precondition_fails_with_its_code(self):
        def mutate(fn, run=None, base=None):
            snap = with_copy_pod(good_snap()) if run else good_snap()
            fn(snap)
            return lib.check_quiesced(snap, BASE, run, REVS)

        self.assertIn("wrong-context", mutate(lambda s: s.update(context="home-lab")))
        self.assertIn("deployment-not-zero:identity", mutate(lambda s: s["deployments"].update(identity=1)))
        self.assertIn("revision-drift:specpulse-hosted-app", mutate(lambda s: s["flux"].update({"specpulse-hosted-app": "x"})))
        self.assertIn("primary-unsettled", mutate(lambda s: s["primary"].update(target="sp-identity-pg-2")))
        self.assertIn("primary-unsettled", mutate(lambda s: s["primary"].update(in_recovery=True)))
        self.assertIn("foreign-identity-session", mutate(lambda s: s.update(sessions=1)))
        self.assertIn("primary-replaced", mutate(lambda s: s["primary"].update(uid="u-other"), run=RUN))
        self.assertIn("attachment-other-node", mutate(lambda s: s["attachments"].append({"pv": "pv-c", "node": "n2", "attached": True, "terminating": False}), run=RUN))
        self.assertIn("copy-pod-moved", mutate(lambda s: s["pods"][-1].update(node="n2"), run=RUN))
        self.assertIn("copy-pod-label", mutate(lambda s: s["pods"][-1]["labels"].clear(), run=RUN))

    def test_active_bootstrap_admin_pod_is_a_writer(self):
        snap = good_snap()
        snap["pods"].append({"uid": "u-kc", "name": "kc-bootstrap-admin", "phase": "Running",
                             "labels": {"app.kubernetes.io/name": "identity"}, "claims": [], "job": None, "owner_refs": []})
        self.assertEqual(lib.check_quiesced(snap, BASE, None, REVS), ["unexpected-pod"])

    def test_terminating_or_same_node_writer_naming_a_claim_is_refused(self):
        snap = with_copy_pod(good_snap())
        snap["pods"].append({"uid": "u-w", "name": "specpulse-hosted-old", "phase": "Running", "node": "n1",
                             "terminating": True, "labels": {}, "claims": ["customers"], "job": None, "owner_refs": []})
        codes = lib.check_quiesced(snap, BASE, RUN, REVS)
        self.assertIn("unexpected-pod", codes)
        self.assertIn("writer-names-claim", codes)

    def test_attachment_before_the_copy_pod_exists_is_refused(self):
        snap = good_snap()
        snap["attachments"] = [{"pv": "pv-c", "node": "n1", "attached": True, "terminating": False}]
        self.assertEqual(lib.check_quiesced(snap, BASE, None, REVS), ["attachment-before-copy-pod"])

    def test_claims_attachments_and_impostor_db_pods_are_refused(self):
        run = RUN
        snap = with_copy_pod(good_snap())
        del snap["claims"]["customers"]
        self.assertIn("claims-not-exactly-two", lib.check_quiesced(snap, BASE, run, REVS))
        snap = with_copy_pod(good_snap())
        snap["claims"]["customers"]["pv"] = "pv-other"
        self.assertIn("claim-pv-changed", lib.check_quiesced(snap, BASE, run, REVS))
        snap = with_copy_pod(good_snap())
        snap["claims"]["control"]["pvc_uid"] = "pvc-recreated"  # same names, a different PVC object
        codes = lib.check_quiesced(snap, BASE, run, REVS)
        self.assertIn("claim-pv-changed", codes)
        self.assertIn("claim-binding-stale", codes)
        for field, value, code in (("phase", "Pending", "claim-not-bound"), ("pv_uid", "", "claim-not-bound"),
                                   ("claim_ref_uid", "someone-else", "claim-binding-stale")):
            snap = with_copy_pod(good_snap())
            snap["claims"]["control"][field] = value
            self.assertIn(code, lib.check_quiesced(snap, BASE, run, REVS), field)
        snap = with_copy_pod(good_snap())
        snap["attachments"] = snap["attachments"][:1]
        self.assertIn("attachments-not-exactly-two", lib.check_quiesced(snap, BASE, run, REVS))
        for patch_ in ({"attached": False}, {"terminating": True}):  # pending / failed attach, or a deletion in flight
            snap = with_copy_pod(good_snap())
            snap["attachments"][0].update(patch_)
            self.assertIn("attachment-not-attached", lib.check_quiesced(snap, BASE, run, REVS), patch_)
        snap = with_copy_pod(good_snap())
        snap["pods"][-1]["claims"] = ["control"]
        self.assertIn("copy-pod-claims", lib.check_quiesced(snap, BASE, run, REVS))
        # a pod that merely LOOKS like a CNPG instance: right name and label, but no controller UID or no recorded instance UID
        snap = good_snap()
        snap["pods"].append({"uid": "u-fake", "name": "sp-identity-pg-9", "phase": "Running", "labels": PGLAB, "claims": [],
                             "job": None, "owner_refs": PGOWN})
        self.assertIn("unexpected-pod", lib.check_quiesced(snap, BASE, None, REVS))  # a UID the baseline never recorded
        snap = good_snap()
        snap["pods"][1]["owner_refs"] = [("Cluster", "sp-identity-pg", "forged-uid")]
        self.assertIn("unexpected-pod", lib.check_quiesced(snap, BASE, None, REVS))
        snap = good_snap()
        snap["cluster_id"] = "other"
        self.assertIn("wrong-cluster", lib.check_quiesced(snap, BASE, None, REVS))
        snap = good_snap()
        snap["cluster"]["uid"] = "replaced-cluster"
        self.assertIn("cnpg-cluster-unverified", lib.check_quiesced(snap, BASE, None, REVS))

    def test_the_installer_job_must_be_complete_even_when_its_pod_is_gone(self):
        snap = good_snap()
        snap["pods"] = [p for p in snap["pods"] if p["job"] is None]  # the Job's pod was garbage-collected
        self.assertEqual(lib.check_quiesced(snap, BASE, None, REVS), [])
        snap["job"]["complete"] = False  # an incomplete Job with NO pod left must not pass
        self.assertIn("installer-not-complete", lib.check_quiesced(snap, BASE, None, REVS))
        snap = good_snap()
        snap["job"]["uid"] = "a-recreated-job"
        self.assertIn("installer-not-complete", lib.check_quiesced(snap, BASE, None, REVS))
        self.assertIn("unexpected-pod", lib.check_quiesced(snap, BASE, None, REVS))

    def test_the_two_samples_must_agree_on_identities(self):
        a, b = good_snap(), good_snap()
        self.assertEqual(lib.stable_between(a, b), [])
        b["primary"]["uid"] = "u-new"
        b["claims"]["control"]["pv_uid"] = "pv-z"
        b["pods"] = b["pods"][:2]
        self.assertEqual(sorted(lib.stable_between(a, b)),
                         ["claims-changed-between-samples", "pod-set-changed-between-samples", "primary-changed-between-samples"])

    def test_cluster_watch_catches_a_transition_the_pod_labels_never_showed(self):
        ev = lambda uid="cl-uid", cur="sp-identity-pg-1", tgt="sp-identity-pg-1": {"uid": uid, "current": cur, "target": tgt}  # noqa: E731
        ok = lambda evs, synced=True, healthy=True: lib.evaluate_cluster_watch(evs, "cl-uid", "sp-identity-pg-1", synced, healthy)  # noqa: E731
        self.assertEqual(ok([ev(), ev()]), [])
        self.assertEqual(ok([ev(), ev(tgt="sp-identity-pg-2")]), ["primary-transition"])  # targetPrimary moved, labels unchanged
        self.assertEqual(ok([ev(), ev(cur="sp-identity-pg-2", tgt="sp-identity-pg-2"), ev()]), ["primary-transition"])  # failover and back
        self.assertEqual(ok([ev(uid="other")]), ["cluster-replaced"])
        self.assertEqual(ok([ev()], synced=False), ["cluster-watch-not-synced"])
        self.assertEqual(ok([ev()], healthy=False), ["cluster-watch-gap"])

    def test_resource_quantities_are_parsed_as_kubernetes_does(self):
        q = lib.parse_quantity
        self.assertEqual((q("100Gi"), q("512Mi"), q("1k"), q("2G"), q("1500m"), q("1e3"), q("0"), q("128974848")),
                         (100 * 2**30, 512 * 2**20, 1000, 2 * 10**9, 1, 1000, 0, 128974848))
        for bad in ("", "Gi", "12XB", "-1", "1 Gi"):
            with self.assertRaises(lib.Refusal, msg=bad):
                q(bad)
        node = {"memory": "64Gi", "ephemeral": "400Gi"}  # realistic Ki/Gi values: NOT bytes
        self.assertEqual(lib.check_resources([node], 8 * 2**30, 50 * 2**30), [])
        self.assertEqual(lib.check_resources([node], 8 * 2**30, 500 * 2**30), ["no-node-fits-the-drill-pod"])
        self.assertEqual(lib.check_resources([dict(node, schedulable=False)], 1, 1), ["no-node-fits-the-drill-pod"])

    def test_isolation_needs_a_positive_control_and_a_clean_probe(self):
        data = "control-loopback PASS\nlive-identity BLOCKED\napiserver BLOCKED\ndns-tcp BLOCKED\npublic BLOCKED\ndns-udp BLOCKED\n"
        ctl = "control-loopback PASS\nlive-identity BLOCKED\napiserver OPEN\ndns-tcp OPEN\npublic OPEN\ndns-udp OPEN\n"
        out = lib.isolation_verdicts(data, ctl, 0, 0)
        self.assertIn("INCONCLUSIVE isolation:live-identity", out)  # the control could not reach it either: no proof
        self.assertTrue(all(ln.startswith("PASS") for ln in out if "live-identity" not in ln and ln != out[-1]), out)
        self.assertEqual(out[-1], "PASS isolation")  # live-identity is the one tolerated INCONCLUSIVE (no positive control possible)
        self.assertEqual(lib.isolation_verdicts(data, ctl.replace("apiserver OPEN", "apiserver BLOCKED"), 0, 0)[-1], "INCONCLUSIVE isolation")
        self.assertEqual(lib.isolation_verdicts(data, ctl, 1, 0)[0], "INCONCLUSIVE isolation:probes-ran")  # failed probe exec
        self.assertTrue(all(ln.startswith("INCONCLUSIVE") for ln in lib.isolation_verdicts(data, ctl, 1, 0)))
        bad = lib.isolation_verdicts(data.replace("public BLOCKED", "public OPEN"), ctl, 0, 0)
        self.assertIn("FAIL isolation:public", bad)
        self.assertEqual(bad[-1], "FAIL isolation")
        self.assertIn("INCONCLUSIVE isolation:public", lib.isolation_verdicts(data, ctl.replace("public OPEN", "public BLOCKED"), 0, 0))
        self.assertIn("INCONCLUSIVE isolation:apiserver", lib.isolation_verdicts(data.replace("apiserver BLOCKED", "apiserver ERR"), ctl, 0, 0))

    def test_a_writer_that_vanishes_before_the_final_sample_still_fails(self):
        pg = {"sp-identity-pg-1": "u-pg1", "sp-identity-pg-2": "u-pg2"}
        ev = lambda uid, name, role=None: {"uid": uid, "name": name, "role": role, "owners": []}  # noqa: E731
        base = [ev("u-copy", "sp-backup-copy"), ev("u-pg1", "sp-identity-pg-1", "primary"), ev("u-pg2", "sp-identity-pg-2", "replica")]
        run = lambda evs, ok=True: lib.evaluate_watch(evs, {"u-copy", "u-inst"}, "sp-identity-pg-1", pg, True, True, ok)  # noqa: E731
        self.assertEqual(run(base), [])
        self.assertEqual(run(base + [ev("u-ghost", "specpulse-hosted-zzz")]), ["transient-writer"])
        self.assertEqual(run(base, False), ["watch-gap"])
        # a failover and failback: the replica was primary for a while
        self.assertEqual(run(base + [ev("u-pg2", "sp-identity-pg-2", "primary")]), ["primary-transition"])
        self.assertEqual(run([ev("u-new", "sp-identity-pg-3", "replica")]), ["pg-pod-replaced"])
        self.assertEqual(lib.evaluate_watch(base, {"u-copy"}, "sp-identity-pg-1", pg, False, True, True), ["watch-not-synced"])
        self.assertEqual(lib.evaluate_watch(base, {"u-copy"}, "sp-identity-pg-1", pg, True, False, True), ["watch-barrier-missing"])

    def test_tar_listing_is_validated_before_extraction(self):
        def m(name, t="f", link="", uid=10001):
            return {"name": name, "type": t, "linkname": link, "uid": uid, "gid": 10001}

        ok = [m("./", "d"), m("./a", "d"), m("./a/app.db"), m("./ln", "l", "a/app.db")]
        self.assertEqual(lib.check_tar_members(ok), [])
        self.assertEqual(lib.check_tar_members([m("../x")]), ["path-escape"])
        self.assertEqual(lib.check_tar_members([m("/etc/x")]), ["path-escape"])
        self.assertIn("duplicate", lib.check_tar_members([m("./a"), m("./a")]))
        self.assertIn("special-or-hardlink", lib.check_tar_members([m("./h", "h")]))
        self.assertIn("special-file", lib.check_tar_members([m("./d", "other")]))
        self.assertIn("foreign-owner", lib.check_tar_members([m("./a", uid=0)]))
        root = {"name": "./", "type": "d", "linkname": "", "uid": 0, "gid": 10001}
        self.assertEqual(lib.check_tar_members([root, m("./a", "d")]), [])  # the archived root is audited separately
        self.assertIn("special-file", lib.check_tar_members([dict(root, type="l")]))
        self.assertIn("link-escape", lib.check_tar_members([m("./l", "l", "../../etc")]))
        self.assertIn("link-escape", lib.check_tar_members([m("./l", "l", "/etc/passwd")]))
        self.assertIn("symlinked-ancestor", lib.check_tar_members([m("./l", "l", "a"), m("./l/x")]))
        # chained links: a -> . then b -> a/../outside climbs out through the first link's resolution
        self.assertIn("link-escape", lib.check_tar_members([m("./a", "l", "."), m("./b", "l", "a/../../outside")]))
        self.assertIn("link-escape", lib.check_tar_members([m("./d", "d"), m("./d/a", "l", ".."), m("./b", "l", "d/a/..")]))
        self.assertIn("link-cycle", lib.check_tar_members([m("./x", "l", "y"), m("./y", "l", "x")]))
        self.assertEqual(lib.check_tar_members([m("./d", "d"), m("./d/f"), m("./l", "l", "d/./f")]), [])
        self.assertIn("duplicate", lib.check_tar_members([m("./a"), m("a")]))  # dot-collapsed names collide

    def test_manifest_binds_ciphertext_and_downloads_are_checked_against_it(self):
        arts = {"pg.age": {"bytes": 10, "sha256": "a" * 64}, "control.age": {"bytes": 20, "sha256": "b" * 64}}
        man = lib.build_manifest("20261214T101500Z", PUB, arts, {"inventory": []})
        self.assertEqual(lib.check_downloaded(man, {"pg.age": (10, "a" * 64), "control.age": (20, "b" * 64)}), [])
        self.assertEqual(lib.check_downloaded(man, {"pg.age": (10, "c" * 64), "control.age": (20, "b" * 64)}),
                         ["artifact-mismatch"])
        self.assertEqual(lib.check_downloaded(man, {"pg.age": (10, "a" * 64)}), ["missing-artifact"])
        self.assertIn("unexpected-artifact", lib.check_downloaded(
            man, {"pg.age": (10, "a" * 64), "control.age": (20, "b" * 64), "x": (1, "d" * 64)}))
        with self.assertRaises(lib.Refusal):
            lib.build_manifest("bad", PUB, arts, {})
        self.assertEqual(len(lib.manifest_digest(lib.json_compact(man))), 64)

    def test_drill_role_grants_exactly_three_verbs(self):
        role = list(yaml.safe_load_all((PKG / "templates/drill-namespace.yaml").read_text()))[3]
        self.assertEqual(role["kind"], "Role")
        self.assertEqual(lib.check_drill_role(role), [])
        wider = copy.deepcopy(role)
        wider["rules"][0]["verbs"].append("delete")
        self.assertEqual(lib.check_drill_role(wider), ["role-verbs"])
        wider = copy.deepcopy(role)
        wider["rules"].append({"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"]})
        self.assertEqual(lib.check_drill_role(wider), ["role-verbs"])


class RehearsalFaultTests(unittest.TestCase):
    def test_the_drive_corruption_always_changes_the_object(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("sp_faults", REPO / "scripts/tests/specpulse-backup-rehearsal/faults.py")
        faults = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(faults)
        for last in range(256):  # the old "set the last byte to zero" was a no-op for last == 0
            data = bytes([7, 8, last])
            self.assertNotEqual(faults.flip_last_bit(data), data, last)
        self.assertNotIn('+ b"\\x00"', (REPO / "scripts/tests/specpulse-backup-rehearsal/rehearsal.py").read_text())
        with self.assertRaises(ValueError):
            faults.flip_last_bit(b"")

    def test_the_bulk_streams_are_not_cut_by_the_short_stage_alarm(self):
        """Finding: drill-hash and drill-feed (a whole archive) were cut at STAGE_LIMIT with no retry, and `set -e` aborted."""
        from specpulse_backup import cli
        self.assertEqual(cli.alarm_limit("drill-hash"), cli.STREAM_LIMIT)
        self.assertEqual(cli.alarm_limit("drill-feed"), cli.STREAM_LIMIT)
        self.assertGreater(cli.STREAM_LIMIT, cli.STAGE_LIMIT)
        for short in ("drill-access", "drill-secret", "drill-verify", "drill-nonempty"):
            self.assertEqual(cli.alarm_limit(short), cli.STAGE_LIMIT, short)
        self.assertIsNone(cli.alarm_limit("backup"))
        self.assertNotIn("renews and retries", pathlib.Path(cli.__file__).read_text())  # the comment promised a retry that never existed

    def test_the_rehearsal_drives_the_production_wrapper_end_to_end(self):
        """Finding: the rehearsal built its own manifest and called the library by hand, so it could pass a set the real drill
        rejects. It must run the wrapper's whole cycle and drill against the simulated cluster, which has watch streams."""
        d = REPO / "scripts/tests/specpulse-backup-rehearsal"
        e2e, sim, main = [(d / n).read_text() for n in ("e2e.py", "kubesim.py", "rehearsal.py")]
        for command in ("baseline", "clock-start", "stopped", "check", "backup", "finalize", "drill", "drill-down"):
            self.assertIn('wrapper("%s"' % command, e2e, command)
        self.assertIn("specpulse-backup.sh", e2e)
        self.assertIn("e2e.wrapper_e2e(", main)
        for needle in ("def watch(", "ADDED", "MODIFIED", "DELETED", "preconditions", "volumeattachments", "kubelet_start"):
            self.assertIn(needle, sim, needle)
        self.assertNotIn("build_manifest", e2e)  # the manifest comes from the production capture, never from the test
        # rounds 4-6 of part 1: the memory ceiling, the memory-backed drill, the source cluster line, the digest and the lock
        for needle in ("SP_DRILL_MEM_CEILING_MIB", "drill-exceeds-memory-ceiling", "drill-mem-ceiling-invalid", "PASS source-cluster-current",
                       '"Memory"', "manifest digest", "recovered the stale lock", "no such object"):
            self.assertIn(needle, e2e, needle)

    def test_the_launcher_forwards_every_documented_override_and_a_missing_leg_module_is_fatal(self):
        """Docker does not inherit host variables: each override the harness documents must be forwarded by name into the driver
        container. The off-site leg's checks are imported unconditionally, and the cleanup never matches production names."""
        d = REPO / "scripts/tests/specpulse-backup-rehearsal"
        launcher = (REPO / "scripts/tests/specpulse-backup-rehearsal.sh").read_text()
        main, e2e = (d / "rehearsal.py").read_text(), (d / "e2e.py").read_text()
        for var in ("SP_E2E_ONLY", "SP_REHEARSAL_APP_IMAGE"):
            self.assertIn("-e %s " % var, launcher, var)
            self.assertTrue(var in main or var in e2e, var)
        self.assertNotIn("except ImportError", main)
        self.assertNotIn("rclone_leg = None", main)
        sim = e2e.split("def sim_containers")[1].split("def wrapper_e2e")[0]
        self.assertNotIn("name=sp-dec-", sim)
        self.assertNotIn("name=sp-dc-", sim)
        self.assertIn("label=", sim)
        # the simulator's own resources are selected by the run label too, never by the sp25r-sim- name prefix
        for tail in ("def sim_pod_containers", "def sim_volumes"):
            body = e2e.split(tail)[1].split("\ndef ")[0]
            self.assertIn("label=", body)
        selectors = e2e.split("def sim_containers")[1]
        self.assertNotIn("name=sp25r-sim-", e2e)
        self.assertNotIn("name=sp-dec-", e2e)
        self.assertNotIn("startswith((\"sp-dec-\"", selectors)
        ksim = (d / "kubesim.py").read_text()
        self.assertIn('"volume", "create", "--label", st["run_label"]', ksim)
        self.assertIn('"--name", cname, "--label", st["run_label"]', ksim)
        self.assertIn('"run_label": RUN_LABEL', e2e)

    @staticmethod
    def _ownership():
        import importlib.util
        spec = importlib.util.spec_from_file_location("sp25r_ownership", REPO / "scripts/tests/specpulse-backup-rehearsal/ownership.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    @staticmethod
    def _fake_docker(resources, live_runs=(), daemon_error=False):
        """A Docker stand-in: resources {(kind, name): labels}; records every removal. Mirrors the arguments ownership.py issues."""
        calls = []

        class R:
            def __init__(self, rc=0, out=b"", err=b""):
                self.returncode, self.stdout, self.stderr = rc, out, err

        def d(*args, check_rc=True, **kw):
            calls.append(args)
            if args[0] == "ps":
                return R(out=("\n".join(live_runs) + "\n").encode())
            if args[1:2] == ("inspect",) or (args[0] in ("volume", "network") and args[1] == "inspect"):
                kind = "container" if args[0] == "container" else args[0]
                have = resources.get((kind, args[-1]))
                if daemon_error:
                    return R(1, err=b"Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?")
                return (R(1, err=("Error response from daemon: get %s: no such %s" % (args[-1], kind)).encode()) if have is None
                        else R(out=json.dumps(have or None).encode()))
            if args[0] == "rm":
                resources.pop(("container", args[-1]), None)
            elif args[:2] == ("volume", "rm"):
                resources.pop(("volume", args[-1]), None)
            elif args[:2] == ("network", "rm"):
                resources.pop(("network", args[-1]), None)
            return R()
        return d, calls

    def test_an_unlabelled_fixed_name_resource_is_refused_and_nothing_is_removed(self):
        own = self._ownership()
        for kind, name in (("volume", "sp25r-rh"), ("volume", "sp25r-simbin"), ("container", "sp25r-binhelper"),
                           ("container", "sp-tool-rh-old"), ("network", "sp25r-net")):
            for foreign in ({}, {"app": "production"}, {own.OWNER_KEY: "someone-else"}):
                res = {(kind, name): foreign}
                d, calls = self._fake_docker(res)
                with self.assertRaises(own.Refused) as cm:
                    own.claim(d, kind, name, run_id="mine")
                self.assertIn(own.OWNER_LABEL, str(cm.exception))
                self.assertIn((kind, name), res, "the foreign resource must still exist")
                self.assertFalse([c for c in calls if "rm" in c], "nothing may be removed: %s" % (calls,))

    def test_a_resource_of_another_live_run_is_refused_and_a_stale_labelled_one_is_removed(self):
        own = self._ownership()
        labelled = {own.OWNER_KEY: "rehearsal", own.RUN_KEY: "other"}
        res = {("volume", "sp25r-rh"): dict(labelled)}
        d, calls = self._fake_docker(res, live_runs=["other"])
        with self.assertRaises(own.Refused) as cm:
            own.claim(d, "volume", "sp25r-rh", run_id="mine")
        self.assertIn("another rehearsal run", str(cm.exception))
        self.assertIn(("volume", "sp25r-rh"), res)
        self.assertFalse([c for c in calls if "rm" in c])
        # the same resource with no live driver is stale: labelled, so it may be removed
        res = {("volume", "sp25r-rh"): dict(labelled)}
        d, calls = self._fake_docker(res)
        self.assertEqual(own.claim(d, "volume", "sp25r-rh", run_id="mine"), "stale-removed")
        self.assertNotIn(("volume", "sp25r-rh"), res)
        self.assertEqual(own.claim(d, "volume", "sp25r-rh", run_id="mine"), "absent")

    def test_a_foreign_container_using_a_name_the_stale_lock_records_is_refused_not_removed(self):
        """Production stale-lock recovery force-removes the containers its lock records: each of the three names is checked."""
        own = self._ownership()
        for name in ("sp-dec-rh-old", "sp-dc-rh-old", "sp-tool-rh-old"):
            res = {("container", name): {"app": "someone-else"}}
            d, calls = self._fake_docker(res)
            with self.assertRaises(own.Refused):
                own.claim(d, "container", name, run_id="mine")
            self.assertIn(("container", name), res)
            self.assertFalse([c for c in calls if "rm" in c])

    def test_an_inspect_failure_that_is_not_a_confirmed_absence_fails_closed(self):
        own = self._ownership()
        for kind, name in (("volume", "sp25r-rh"), ("volume", "sp25r-simbin"), ("container", "sp-dec-rh-old"), ("network", "sp25r-net")):
            res = {(kind, name): {}}
            d, calls = self._fake_docker(res, daemon_error=True)
            with self.assertRaises(own.Refused) as cm:
                own.claim(d, kind, name, run_id="mine")
            self.assertIn("cannot tell", str(cm.exception))
            self.assertFalse([c for c in calls if "rm" in c])
            self.assertIn((kind, name), res)
        # the absence answers Docker 29 gives (lowercase) and older ones (capitalised) are recognised, case-insensitively
        class R:
            returncode, stdout = 1, b""
            def __init__(self, err):
                self.stderr = err
        for msg in (b"Error response from daemon: get x: no such volume", b"Error: No such object: x", b"Error: No such container: x",
                    b"Error response from daemon: network x not found"):
            self.assertIsNone(own.labels_of(lambda *a, **k: R(msg), "volume", "x"), msg)

    def test_a_volume_created_without_this_runs_labels_is_refused_after_creation(self):
        own = self._ownership()
        for foreign in ({}, {own.OWNER_KEY: "rehearsal"}, {own.OWNER_KEY: "rehearsal", own.RUN_KEY: "other"}):
            res = {("volume", "sp25r-rh"): foreign}  # `volume create` returned an existing, unlabelled or other-run volume
            d, calls = self._fake_docker(res)
            with self.assertRaises(own.Refused):
                own.require_ours(d, "volume", "sp25r-rh", run_id="mine")
            self.assertFalse([c for c in calls if "rm" in c])
        res = {("volume", "sp25r-rh"): {own.OWNER_KEY: "rehearsal", own.RUN_KEY: "mine"}}
        d, _ = self._fake_docker(res)
        own.require_ours(d, "volume", "sp25r-rh", run_id="mine")

    def test_the_single_instance_guard_refuses_another_live_driver_but_not_our_own(self):
        own = self._ownership()
        d, _ = self._fake_docker({}, live_runs=["mine"])
        own.guard_single_instance(d, run_id="mine")
        d, _ = self._fake_docker({}, live_runs=["mine", "theirs"])
        with self.assertRaises(own.Refused) as cm:
            own.guard_single_instance(d, run_id="mine")
        self.assertIn("theirs", str(cm.exception))

    def test_every_fixed_name_the_rehearsal_creates_is_claimed_labelled_and_the_launcher_guards(self):
        d = REPO / "scripts/tests/specpulse-backup-rehearsal"
        main, e2e, ksim = (d / "rehearsal.py").read_text(), (d / "e2e.py").read_text(), (d / "kubesim.py").read_text()
        launcher = (REPO / "scripts/tests/specpulse-backup-rehearsal.sh").read_text()
        self.assertIn('own.claim(d, "container", P + name)', main)
        self.assertIn('own.claim(d, "volume", P + name)', main)
        self.assertIn('own.claim(d, "network", NET)', main)
        self.assertIn("own.guard_single_instance(d)", main)
        self.assertNotIn('check_rc=False)\n        entry_smoke', main)  # the network create is no longer tolerant of an existing one
        self.assertNotIn('d("run", "-d", "--name", P', main)  # every named container goes through the claiming helper
        for needle in ('own.claim(d, "volume", "sp25r-simbin")', 'own.claim(d, "container", "sp25r-binhelper")',
                       'LOCK_RECOVERY_NAMES = ("sp-dec-rh-old", "sp-dc-rh-old", "sp-tool-rh-old")',
                       "for stale_name in LOCK_RECOVERY_NAMES:\n        own.claim(d, \"container\", stale_name)"):
            self.assertIn(needle, e2e)
        # the synthetic stale lock names exactly the claimed containers, and the claims precede the lock directory and its file
        rec = e2e.split("def _lock_recovery")[1]
        self.assertLess(rec.index("own.claim(d, \"container\", stale_name)"), rec.index("lock.mkdir()"))
        self.assertIn('"".join(n + "\\n" for n in LOCK_RECOVERY_NAMES)', rec)
        self.assertNotIn("sp-dec-rh-old\\n", rec)  # no hand-written second list that could drift from the claimed one
        self.assertIn("own.require_ours(", main)
        self.assertIn('own.require_ours(d, "volume", "sp25r-simbin")', e2e)
        self.assertIn("no such (volume|object)", launcher)
        self.assertIn('"rehearsal $run_id"', launcher)
        self.assertLess(launcher.index('"rehearsal $run_id"'), launcher.index("trap "))
        self.assertIn("vol_exists", launcher)
        self.assertIn("sp25r.owner=rehearsal", e2e)  # the docker shim
        self.assertIn("OWNER", ksim)
        self.assertIn("refusing to reuse", ksim)
        # launcher: refuse while a driver runs; sweep and remove only what carries the owner label; label the volume and the driver
        self.assertLess(launcher.index("label=sp25r.role=driver"), launcher.index("docker volume create"))
        self.assertIn("exit 1", launcher)
        self.assertIn("--filter label=sp25r.owner=rehearsal", launcher)
        self.assertIn('"sp25r.owner"}}\' sp25r-rh)" != rehearsal', launcher)
        self.assertIn("docker volume create --label sp25r.owner=rehearsal", launcher)
        self.assertIn("--label sp25r.role=driver", launcher)
        self.assertLess(launcher.index("docker volume create"), launcher.index("trap "))  # a refusal never arms the volume removal

    def test_the_rehearsal_follows_the_app_layer_digest_not_a_hardcoded_one_nor_the_install_jobs(self):
        """ailab #2375 moves the app pins (prepare, web, provision) while the install Job keeps its digest: the tooling follows the
        running stack, and so does the rehearsal."""
        d = REPO / "scripts/tests/specpulse-backup-rehearsal"
        main = (d / "rehearsal.py").read_text()
        self.assertIn("app/deployment.yaml", main)
        self.assertNotIn("install/job.yaml", main)
        for path in list(d.glob("*.py")) + list((REPO / "scripts/specpulse_backup").glob("*.py")) + [REPO / "scripts/specpulse-backup.sh"]:
            self.assertNotRegex(path.read_text(), r"sha256:[0-9a-f]{64}.*specpulse@|specpulse@sha256:[0-9a-f]{64}", str(path))
        app = (REPO / "kubernetes/apps/specpulse-hosted/app/deployment.yaml").read_text()
        pins = set(re.findall(r"image:\s*(\S+/specpulse@sha256:[0-9a-f]{64})", app))
        self.assertEqual(len(pins), 1, pins)  # one digest across prepare, web and provision, which the rehearsal reads


class BarrierAndDescribeTests(unittest.TestCase):
    def test_isolation_fails_when_the_data_pod_reaches_a_target_the_control_cannot(self):
        data = "control-loopback PASS\nlive-identity OPEN\napiserver BLOCKED\ndns-tcp BLOCKED\npublic BLOCKED\ndns-udp BLOCKED\n"
        ctl = "control-loopback PASS\nlive-identity BLOCKED\napiserver OPEN\ndns-tcp OPEN\npublic OPEN\ndns-udp OPEN\n"
        for state in ("OPEN", "REACHED"):
            out = lib.isolation_verdicts(data.replace("live-identity OPEN", "live-identity " + state), ctl, 0, 0)
            self.assertIn("FAIL isolation:live-identity", out)
            self.assertEqual(out[-1], "FAIL isolation")  # the tolerated INCONCLUSIVE can never mask a reach
        # even a failed probe exec or a missing control does not turn a reach into a pass
        self.assertEqual(lib.isolation_verdicts(data, ctl, 1, 1)[-1], "FAIL isolation")

    def test_cluster_watch_end_barrier_waits_for_the_final_resource_version(self):
        import json
        import subprocess
        script = ("import json,sys,time\n"
                  "def ev(t,rv,tgt): print(json.dumps({'type':t,'object':{'metadata':{'uid':'cl','resourceVersion':rv},"
                  "'status':{'currentPrimary':'a','targetPrimary':tgt}}}),flush=True)\n"
                  "ev('ADDED','1','a'); time.sleep(1.5); ev('MODIFIED','2','b'); time.sleep(1.5); ev('MODIFIED','3','a'); time.sleep(30)\n")
        w = watch.Watch([sys.executable, "-c", script])
        w.start()
        self.addCleanup(w.stop)
        self.assertTrue(w.wait_for(lambda e: e.get("type") == "ADDED", 10))
        # the pod barrier has been reached long ago; the Cluster's final version is 3 and its events are still in flight
        old = [watch.cluster_event(e) for e in list(w.events)]
        self.assertEqual(lib.evaluate_cluster_watch(old, "cl", "a", True, True), [])  # judged at once, the flip is MISSED
        self.assertEqual(lib.evaluate_cluster_watch(old, "cl", "a", True, True, barrier_reached=False), ["cluster-watch-barrier-not-reached"])
        self.assertTrue(w.wait_for(lambda e: e["object"]["metadata"]["resourceVersion"] == "3", 20))
        events, healthy = w.stop()
        codes = lib.evaluate_cluster_watch([watch.cluster_event(e) for e in events], "cl", "a", True, healthy, True)
        self.assertEqual(codes, ["primary-transition"])  # the flip AND its reversal were delivered before the barrier
        self.assertFalse(w.wait_for(lambda e: e["object"]["metadata"]["resourceVersion"] == "99", 1))  # never reached: refused

    def test_cmd_backup_waits_on_the_cluster_barrier_before_judging_the_watch(self):
        src = (PKG / "cli.py").read_text()
        body = src.split("def cmd_backup")[1]
        self.assertLess(body.index("creached = cw.wait_for"), body.index("cevents, chealthy = cw.stop()"))
        self.assertIn("chealthy, creached)", body)

    def test_describe_deletes_each_workspace_copy_at_once(self):
        from specpulse_backup import podjob
        verify = podjob.verify  # the module object podjob itself uses
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25desc-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        control, customers = tmp / "control", tmp / "customers"
        control.mkdir()
        (control / "identity.db").write_bytes(b"x")
        for n in range(6):
            d = customers / "workspaces" / ("w%d" % n)
            d.mkdir(parents=True)
            (d / "app.db").write_bytes(b"x" * 100)
            (d / "app.db-wal").write_bytes(b"w" * 10)
        disp = tmp / "scratch"
        peaks = []
        real = (podjob.DISPOSABLE, verify.describe_db, verify._open, verify.provisioned)
        self.addCleanup(lambda: (setattr(podjob, "DISPOSABLE", real[0]), setattr(verify, "describe_db", real[1]),
                                 setattr(verify, "_open", real[2]), setattr(verify, "provisioned", real[3])))

        def fake_describe(path):
            peaks.append(sorted(str(p.relative_to(disp)) for p in disp.rglob("*") if p.is_file()))
            return {}

        class Conn:
            def close(self):
                pass
        podjob.DISPOSABLE = disp
        verify.describe_db = fake_describe
        verify._open = lambda p: Conn()
        verify.provisioned = lambda c: []
        buf = io.StringIO()
        old, sys.stdout = sys.stdout, buf
        try:
            podjob.job_describe(str(control), str(customers))
        finally:
            sys.stdout = old
        self.assertEqual(len(peaks), 7)
        for listing in peaks:  # identity.db (kept) plus at most the copy being described and its sidecar
            self.assertLessEqual(len([f for f in listing if "workspaces" in f]), 2, listing)
        self.assertFalse(disp.exists())


class KubeTests(unittest.TestCase):
    def test_every_command_pins_the_context_and_exec_is_binary(self):
        k = kube.Kube()
        argv = k.exec_argv("sp-identity-pg-1", "postgres", ["pg_dump", "-Fc", "identity"])
        self.assertEqual(argv[:3], ["kubectl", "--context", "admin@ai"])
        self.assertNotIn("-t", argv)
        self.assertNotIn("--tty", argv)
        self.assertIn("-i", argv)
        self.assertNotIn("-i", k.exec_argv("p", "c", ["true"], stdin=False))

    def test_snapshot_builder_from_kubectl_json(self):
        raw = {
            "context": "admin@ai", "cluster_id": "cid",
            "deployments": {"items": [{"metadata": {"name": "identity"}, "spec": {"replicas": 0}},
                                      {"metadata": {"name": "specpulse-hosted"}, "spec": {"replicas": 0}}]},
            "pods": {"items": [{"metadata": {"uid": "u1", "name": "install-r2-abc", "labels": {},
                                             "ownerReferences": [{"kind": "Job", "name": "install-r2", "uid": "ju"}]},
                                "status": {"phase": "Succeeded"}, "spec": {"nodeName": "n1", "volumes": []}},
                               {"metadata": {"uid": "u2", "name": "sp-identity-pg-1", "deletionTimestamp": "t"},
                                "status": {"phase": "Running"},
                                "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": "sp-identity-pg-1"}}]}}]},
            "flux": {"items": [{"metadata": {"name": "specpulse-hosted-app"}, "status": {"lastAppliedRevision": "r"}}]},
            "pvcs": {"items": [{"metadata": {"name": "control", "uid": "pc"}, "spec": {"volumeName": "pv-c"}, "status": {"phase": "Bound"}},
                               {"metadata": {"name": "customers", "uid": "pd"}, "spec": {"volumeName": "pv-d"}, "status": {"phase": "Pending"}},
                               {"metadata": {"name": "other"}, "spec": {"volumeName": "pv-x"}}]},
            "pvs": {"items": [{"metadata": {"name": "pv-c", "uid": "pvc1"}, "spec": {"claimRef": {"uid": "pc"}}},
                              {"metadata": {"name": "pv-d", "uid": "pvd1"}, "spec": {"claimRef": {"uid": "stale"}}}]},
            "attachments": {"items": [{"metadata": {}, "spec": {"source": {"persistentVolumeName": "pv-c"}, "nodeName": "n1"},
                                       "status": {"attached": False}},
                                      {"metadata": {"deletionTimestamp": "t"}, "spec": {"source": {"persistentVolumeName": "pv-d"}, "nodeName": "n1"},
                                       "status": {"attached": True}},
                                      {"metadata": {}, "spec": {"source": {"persistentVolumeName": "pv-x"}, "nodeName": "n2"}}]},
            "cluster": {"metadata": {"uid": "cl", "resourceVersion": "7"},
                        "status": {"currentPrimary": "sp-identity-pg-1", "targetPrimary": "sp-identity-pg-1"}},
            "primary_uid": "u2", "in_recovery": False, "sessions": 0,
            "installer_job": {"metadata": {"uid": "ju"}, "status": {"succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]}},
        }
        snap = kube.build_snapshot(raw)
        self.assertEqual(snap["claims"]["control"], {"pvc_uid": "pc", "pv": "pv-c", "phase": "Bound", "pv_uid": "pvc1", "claim_ref_uid": "pc"})
        self.assertEqual(snap["claims"]["customers"]["phase"], "Pending")  # a populated volumeName is NOT proof of binding
        self.assertEqual(snap["claims"]["customers"]["claim_ref_uid"], "stale")
        self.assertEqual(snap["attachments"], [{"pv": "pv-c", "node": "n1", "attached": False, "terminating": False},
                                               {"pv": "pv-d", "node": "n1", "attached": True, "terminating": True}])
        self.assertTrue(snap["pods"][1]["terminating"])
        self.assertEqual(snap["pods"][0]["job"], "install-r2")
        self.assertEqual(snap["pods"][0]["owner_refs"], [("Job", "install-r2", "ju")])
        self.assertEqual(snap["job"], {"uid": "ju", "complete": True})
        self.assertEqual(snap["cluster"], {"uid": "cl", "current": "sp-identity-pg-1", "target": "sp-identity-pg-1"})
        raw["installer_job"]["status"] = {"succeeded": 1}  # a succeeded count without the Complete condition is not Complete
        self.assertFalse(kube.build_snapshot(raw)["job"]["complete"])

    def test_every_kubectl_call_is_clamped_to_the_remaining_outage_budget(self):
        seen = []

        class Done:
            stdout = b"{}"

        def runner(argv, **kw):
            seen.append(kw["timeout"])
            return Done()

        left = [100.0]
        k = kube.Kube(runner=runner, remaining=lambda: left[0])
        k.json("get", "pods")
        left[0] = 7.4
        k.text("get", "pods")
        k.json("get", "pods")
        self.assertEqual(seen, [60, 7, 7])  # several consecutive slow calls never exceed what is left
        left[0] = 0
        with self.assertRaises(lib.Refusal):
            k.json("get", "pods")


def have(tool):
    return shutil.which(tool) is not None


@unittest.skipUnless(have("age") and have("age-keygen"), "age is a tooling-container dependency")
class CaptureTests(unittest.TestCase):
    """Fault injection on the real capture path with real age and throwaway keys created here."""

    def setUp(self):
        import subprocess
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25cap-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.idfile = self.tmp / "id.txt"
        out = subprocess.run(["age-keygen", "-o", str(self.idfile)], capture_output=True, text=True)
        self.pub = [w for w in out.stderr.split() if w.startswith("age1")][-1]
        other = subprocess.run(["age-keygen"], capture_output=True, text=True)
        self.other_id = self.tmp / "other.txt"
        self.other_id.write_text(other.stdout)
        self.data = os.urandom(2_500_000)
        self.src = self.tmp / "plain.bin"
        self.src.write_bytes(self.data)
        self.pt = str(PKG / "passthru.py")
        self.staging = self.tmp / "stage"

    def producer(self, script):
        return ["sh", "-c", script.replace("PT", "%s -I %s" % (sys.executable, self.pt)).replace("SRC", str(self.src))]

    def cap(self, argv, age="age", ttl=60):
        import time
        return capture.capture_stream(argv, self.pub, self.staging, "pg", time.time() + ttl, age=age)

    def staged(self):
        return sorted(p.name for p in self.staging.iterdir()) if self.staging.exists() else []

    def decrypt(self, idfile, path):
        import subprocess
        return subprocess.run(["age", "-d", "-i", str(idfile), str(path)], capture_output=True)

    def test_good_capture_roundtrips_and_the_key_only_decrypts_with_the_right_identity(self):
        rec = self.cap(self.producer("PT < SRC"))
        self.assertEqual((rec["plain_bytes"], rec["plain_sha256"]),
                         (len(self.data), __import__("hashlib").sha256(self.data).hexdigest()))
        self.assertEqual(self.decrypt(self.idfile, self.staging / "pg.age").stdout, self.data)
        self.assertNotEqual(self.decrypt(self.other_id, self.staging / "pg.age").returncode, 0)
        self.assertEqual(capture.verify_public(self.staging, {"pg.age": rec}), [])

    def test_transport_cut_after_the_producer_is_refused_and_leaves_nothing(self):
        # passthru forwarded everything and framed it, but only 100 bytes reached us
        t = self.tmp
        argv = self.producer("PT < SRC > %s/t 2> %s/e; head -c 100 %s/t; cat %s/e >&2" % (t, t, t, t))
        with self.assertRaises(capture.CaptureError) as cm:
            self.cap(argv)
        self.assertIn("byte-count", str(cm.exception))
        self.assertEqual(self.staged(), [])

    def test_failed_remote_missing_frame_and_dead_pipe_are_refused(self):
        for script, code in (("PT < SRC; exit 3", "remote-status"), ("cat SRC", "no-frame"),
                             ("PT < SRC | head -c 10", "no-frame")):
            with self.assertRaises(capture.CaptureError, msg=script) as cm:
                self.cap(self.producer(script))
            self.assertIn(code, str(cm.exception), script)
            self.assertEqual(self.staged(), [], script)

    def test_slow_storage_cannot_overrun_the_deadline_while_hashing_verifying_or_publishing(self):
        """Finding: the post-encryption hashing loop and verify_public had no deadline, so a set could publish after it."""
        import time
        from unittest import mock
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25slow-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        staging = tmp / ".staging"
        staging.mkdir()
        (staging / "pg.age").write_bytes(b"x" * 5000)
        clock = iter(range(1000, 100000))  # every call to time.time() is one second later: a slow read
        with mock.patch.object(capture, "CHUNK", 1000), mock.patch.object(capture.time, "time", lambda: next(clock)):
            with self.assertRaises(capture.CaptureError) as ctx:
                capture.sha256_file(staging / "pg.age", 1003)  # the 4th chunk read is past the deadline
            self.assertEqual(str(ctx.exception), "deadline")
            with self.assertRaises(capture.CaptureError):
                capture.verify_public(staging, {"pg.age": {"sha256": "0" * 64, "bytes": 5000}}, 1003)
        # immediately before publication
        with mock.patch.object(capture.time, "time", lambda: 5000):
            with self.assertRaises(capture.CaptureError):
                capture.publish(staging, tmp / "final", 4999)
        self.assertFalse((tmp / "final").exists())
        self.assertTrue(staging.exists())
        self.assertFalse((staging / "COMPLETE").exists())  # not even the marker was written
        self.assertEqual(capture.sha256_file(staging / "pg.age")[1], 5000)  # no deadline: unchanged behaviour
        self.assertEqual(capture.publish(staging, tmp / "final", time.time() + 60), tmp / "final")
        # the manifest digest that is printed is read from the STAGED file under the deadline, never after the rename
        with mock.patch.object(capture, "CHUNK", 1000), mock.patch.object(capture.time, "time", lambda: next(clock)):
            (tmp / "manifest.age").write_bytes(b"m" * 5000)
            with self.assertRaises(capture.CaptureError):
                capture.sha256_file(tmp / "manifest.age", next(clock) + 2)
        src = (PKG / "cli.py").read_text()
        self.assertIn('capture.sha256_file(staging / "manifest.age", deadline)', src)
        self.assertLess(src.index('capture.sha256_file(staging / "manifest.age", deadline)'), src.index("capture.publish(staging, final, deadline)"))
        self.assertNotIn('sha256_file(final / "manifest.age")', src)
        src = (PKG / "cli.py").read_text()
        self.assertIn("capture.verify_public(staging, artifacts, deadline)", src)
        self.assertIn("capture.publish(staging, final, deadline)", src)

    def test_age_failure_and_deadline_are_refused(self):
        with self.assertRaises(capture.CaptureError):
            self.cap(self.producer("PT < SRC"), age="false")
        with self.assertRaises(capture.CaptureError) as cm:
            self.cap(["sh", "-c", "exec sleep 30"], ttl=1)
        self.assertEqual(str(cm.exception), "deadline")
        self.assertEqual(self.staged(), [])

    def relay(self, identity, consumer, path, rec, tar=False):
        """The production stream functions over a real decryptor, as the wrapper pipes them."""
        import subprocess
        dec = subprocess.Popen(["age", "-d", "-i", str(identity), str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            codes = stream.feed_stream(dec.stdout, consumer, rec)
        finally:
            dec.stdout.close()
        if dec.wait() != 0:
            codes.append("decrypt-failed")
        return sorted(set(codes))

    def test_corrupt_last_chunk_fails_even_when_the_consumer_stops_early(self):
        rec = self.cap(self.producer("PT < SRC"))
        path = self.staging / "pg.age"
        raw = bytearray(path.read_bytes())
        raw[-1] ^= 1
        path.write_bytes(bytes(raw))
        codes = self.relay(self.idfile, ["sh", "-c", "head -c 5 >/dev/null"], path, rec)
        self.assertIn("decrypt-failed", codes)

    def test_relay_accepts_a_good_set_and_flags_an_early_stopping_consumer(self):
        rec = self.cap(self.producer("PT < SRC"))
        path = self.staging / "pg.age"
        sink = self.tmp / "sink"
        self.assertEqual(self.relay(self.idfile, ["sh", "-c", "cat > %s" % sink], path, rec), [])
        self.assertEqual(sink.read_bytes(), self.data)
        self.assertEqual(self.relay(self.idfile, ["sh", "-c", "head -c 5 >/dev/null"], path, rec), ["consumer-stopped-early"])
        self.assertIn("decrypt-failed", self.relay(self.other_id, ["cat"], path, rec))
        # the second pass is bound to the manifest: bytes that differ from the first pass's digest fail
        self.assertIn("plaintext-mismatch", self.relay(self.idfile, ["cat"], path, dict(rec, plain_sha256="0" * 64)))

    def test_hash_pass_authenticates_everything_and_checks_the_tar_listing(self):
        import io
        import subprocess
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            d = tarfile.TarInfo("./a")
            d.type, d.uid, d.gid = tarfile.DIRTYPE, 10001, 10001
            tf.addfile(d)
            ln = tarfile.TarInfo("./l")
            ln.type, ln.linkname, ln.uid, ln.gid = tarfile.SYMTYPE, "../../etc", 10001, 10001
            tf.addfile(ln)
        data = buf.getvalue()
        import hashlib
        rec = {"plain_sha256": hashlib.sha256(data).hexdigest(), "plain_bytes": len(data)}
        self.assertEqual(stream.hash_stream(io.BytesIO(data), rec, True), ["link-escape"])
        self.assertEqual(stream.hash_stream(io.BytesIO(data), dict(rec, plain_bytes=1), False), ["plaintext-mismatch"])
        self.assertEqual(stream.hash_stream(io.BytesIO(data), rec, False), [])
        del subprocess

    def test_mixed_generation_is_refused_and_the_previous_set_is_kept(self):
        rec1 = self.cap(self.producer("PT < SRC"))
        sets = self.tmp / "sets"
        sets.mkdir()
        gen1 = capture.publish(self.staging, sets / "20261214T100000Z")
        self.assertTrue((gen1 / "COMPLETE").exists())
        self.src.write_bytes(os.urandom(1000))
        rec2 = self.cap(self.producer("PT < SRC"))
        self.assertNotEqual(rec1["sha256"], rec2["sha256"])
        self.assertEqual(capture.verify_public(self.staging, {"pg.age": rec1}), ["artifact-mismatch"])
        with self.assertRaises(lib.Refusal):
            capture.publish(self.staging, sets / "20261214T100000Z")  # never overwrites a generation
        self.assertTrue((gen1 / "pg.age").exists())

    def test_concurrent_capture_is_refused(self):
        with capture.SetLock(self.tmp):
            with self.assertRaises(lib.Refusal):
                with capture.SetLock(self.tmp):
                    pass
        with capture.SetLock(self.tmp):
            pass


class TemplatePolicyTests(unittest.TestCase):
    def docs(self, name):
        return [d for d in yaml.safe_load_all((PKG / "templates" / name).read_text()) if d]

    def test_copy_pod_is_read_only_dedicated_and_unprivileged(self):
        pod, netpol = self.docs("copy-pod.yaml")
        spec = pod["spec"]
        self.assertNotIn("fsGroup", spec["securityContext"])
        self.assertEqual(pod["metadata"]["labels"], lib.COPY_LABEL)
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertIn("activeDeadlineSeconds", spec)
        for vol in spec["volumes"]:
            if "persistentVolumeClaim" in vol:
                self.assertTrue(vol["persistentVolumeClaim"]["readOnly"], vol["name"])
        c = spec["containers"][0]
        self.assertEqual(c["image"], "__APP_IMAGE__")  # bound to the running baseline's digest at render time
        for m in c["volumeMounts"]:
            if m["name"] in ("control", "customers"):
                self.assertTrue(m["readOnly"], m["name"])
        self.assertEqual({m["name"] for m in c["volumeMounts"] if not m.get("readOnly")}, {"scratch"})
        self.assertEqual(c["securityContext"]["capabilities"], {"drop": ["ALL"]})
        self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual((spec["securityContext"]["runAsUser"], spec["securityContext"]["runAsGroup"]), (10001, 10001))
        self.assertEqual(sorted(netpol["spec"]["policyTypes"]), ["Egress", "Ingress"])
        self.assertNotIn("ingress", netpol["spec"])
        self.assertNotIn("egress", netpol["spec"])
        self.assertEqual(netpol["spec"]["podSelector"]["matchLabels"], lib.COPY_LABEL)

    def test_copy_pod_label_matches_no_existing_policy_or_workload_selector(self):
        root = REPO / "kubernetes/apps/specpulse-hosted"
        for path in root.rglob("*.yaml"):
            if "sops" in path.name:
                continue
            text = path.read_text()
            self.assertNotIn("specpulse-backup-copy", text, path.name)

    def test_pod_templates_pin_no_image_of_their_own(self):
        # every image is bound to the recorded baseline / manifest at render time, so a restore can never silently use
        # a different application image than the one the data was written under
        for name in ("copy-pod.yaml", "drill-pod.yaml"):
            self.assertNotIn("@sha256:", (PKG / "templates" / name).read_text(), name)

    def test_drill_namespace_denies_everything_and_scopes_the_data_client(self):
        ns, deny, sa, role, binding, allow = self.docs("drill-namespace.yaml")
        # the ONLY egress allowance selects the data-less control pod, never the data pod
        self.assertEqual(allow["spec"]["podSelector"]["matchLabels"], {"ailab.io/purpose": "specpulse-restore-drill-control"})
        self.assertEqual(allow["spec"]["policyTypes"], ["Egress"])
        self.assertEqual(ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"], "restricted")
        self.assertEqual(deny["spec"], {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})
        self.assertFalse(sa["automountServiceAccountToken"])
        self.assertEqual(lib.check_drill_role(role), [])
        self.assertEqual(binding["subjects"][0]["namespace"], "sp-restore-drill")

    def test_drill_pod_gates_containers_and_keeps_data_off_the_network_and_secrets(self):
        pod, control = self.docs("drill-pod.yaml")
        self.assertEqual([c["name"] for c in control["spec"]["containers"]], ["probe"])
        self.assertNotIn("volumeMounts", control["spec"]["containers"][0])  # the control pod carries no data
        self.assertIn("KC_METRICS_ENABLED", (PKG / "templates/drill-pod.yaml").read_text())
        spec = pod["spec"]
        names = [c["name"] for c in spec["containers"]]
        self.assertEqual(names, ["postgres", "verify", "keycloak", "app"])
        cmds = {c["name"]: " ".join(c.get("command", [])) for c in spec["containers"]}
        self.assertIn("/gate/keycloak", cmds["keycloak"])
        self.assertIn("/gate/app", cmds["app"])
        self.assertIn("log_statement=none", cmds["postgres"])
        self.assertIn("log_min_error_statement=panic", cmds["postgres"])
        text = (PKG / "templates/drill-pod.yaml").read_text()
        self.assertNotIn("secretKeyRef", text)
        self.assertNotIn("persistentVolumeClaim", text)
        self.assertNotIn("hostPath", text)
        self.assertIn("scheduled=False", text)
        self.assertEqual(spec["automountServiceAccountToken"], False)
        for vol in spec["volumes"]:
            self.assertIn("emptyDir", vol, vol["name"])
        by = {v["name"]: v["emptyDir"] for v in spec["volumes"]}
        for name in by:  # EVERY volume is memory-backed, whatever the inventory size
            self.assertEqual(by[name]["medium"], "Memory", name)
        self.assertNotIn("__CUSTOMERS_MEDIUM__", text)
        for c in spec["containers"]:
            sc = c["securityContext"]
            self.assertFalse(sc["allowPrivilegeEscalation"], c["name"])
            self.assertEqual(sc["capabilities"], {"drop": ["ALL"]}, c["name"])
            self.assertTrue(sc["runAsNonRoot"], c["name"])
            self.assertIn("limits", c["resources"], c["name"])
        self.assertEqual([c["image"] for c in spec["containers"]][1:],
                         ["__APP_IMAGE__", "__KEYCLOAK_IMAGE__", "__APP_IMAGE__"])
        self.assertTrue(spec["containers"][0]["image"].startswith("__CNPG"))

    def test_a_large_inventory_is_sized_in_memory_or_refused_never_moved_to_disk(self):
        """Finding: at 256 MiB or more the customers volume silently became disk-backed (decrypted data on node storage)."""
        gib = 2**30
        for size in (10 * 2**20, 255 * 2**20, 256 * 2**20, 3 * gib):
            sizes, codes = lib.drill_sizing(size, 1 * 2**20, 50 * 2**20)
            self.assertEqual(codes, [], size)
            self.assertGreaterEqual(sizes["customers"], size * 2 // 2**20)  # the volume holds the data
            self.assertGreaterEqual(sizes["verify"], sizes["customers"])      # and the container's limit covers the volume
        sizes, codes = lib.drill_sizing(40 * gib, 2**20, 2**20)
        self.assertEqual(codes, ["drill-exceeds-memory-ceiling"])
        self.assertEqual(lib.drill_sizing(40 * gib, 2**20, 2**20, 10**9)[1], [])  # the ceiling is configurable
        source = (PKG / "cli.py").read_text()
        self.assertNotIn("cust_mem", source)  # no disk fallback branch
        self.assertIn("SP_DRILL_MEM_CEILING_MIB", source)

    def test_every_placeholder_is_filled_by_the_renderer(self):
        from specpulse_backup import cli
        subs = dict(RUN="r", DEADLINE=1, CNPG_IMAGE="c@sha256:" + "0" * 64, APP_IMAGE="a@sha256:" + "1" * 64,
                    KEYCLOAK_IMAGE="k@sha256:" + "2" * 64, CUSTOMERS_LIMIT="1Mi", PG_LIMIT="1Mi",
                    PG_MEM="1Mi", CONTROL_LIMIT="1Mi", VERIFY_MEM="1Mi")
        for name in ("copy-pod.yaml", "drill-pod.yaml", "drill-namespace.yaml"):
            yaml.safe_load_all(cli.render(name, **subs))
        with self.assertRaises(lib.Refusal):
            cli.render("drill-pod.yaml", RUN="r")

    def test_templates_are_in_no_flux_path(self):
        ks = (REPO / "kubernetes/apps/clusters/ai/specpulse-hosted.yaml").read_text()
        self.assertNotIn("specpulse_backup", ks)
        self.assertNotIn("backup", yaml.safe_dump([d["spec"]["path"] for d in yaml.safe_load_all(ks) if d]))
        self.assertFalse(list((REPO / "kubernetes/apps/specpulse-hosted").rglob("copy-pod*")))

    def test_recipients_file_is_absent_or_exactly_one_valid_public_recipient(self):
        path = REPO / "kubernetes/apps/specpulse-hosted/backup/recipients.txt"
        self.assertEqual(lib.recipients_file_state(path.read_text() if path.exists() else None), [])


class WatchReaderTests(unittest.TestCase):
    """The real event reader over a stand-in stream process."""

    def ev(self, typ, name, uid, role=None, ann=None):
        import json
        labels = {"cnpg.io/instanceRole": role} if role else {}
        return json.dumps({"type": typ, "object": {"metadata": {"name": name, "uid": uid, "labels": labels,
                                                                  "annotations": ann or {}, "ownerReferences": []}}})

    def run_watch(self, lines, tail="exec sleep 30", wait=None):
        import shlex
        w = watch.Watch(["sh", "-c", "printf '%%s\\n' %s; %s" % (" ".join(shlex.quote(x) for x in lines), tail)])
        w.start()
        ok = w.wait_for(wait or (lambda e: True), 5)
        events, healthy = w.stop()
        return ok, events, healthy

    def test_initial_objects_and_barrier_are_seen_and_a_live_stream_is_healthy(self):
        lines = [self.ev("ADDED", "sp-identity-pg-1", "u1", "primary"), self.ev("ADDED", "install-r1-x", "u-inst"),
                 self.ev("MODIFIED", "sp-backup-copy", "u-copy", ann={"ailab.io/barrier": "tok"})]
        ok, events, healthy = self.run_watch(lines, wait=lambda e: e["object"]["metadata"]["annotations"].get("ailab.io/barrier") == "tok")
        self.assertTrue(ok)
        self.assertTrue(healthy)
        evs = [watch.pod_event(e) for e in events]
        self.assertEqual([e["name"] for e in evs], ["sp-identity-pg-1", "install-r1-x", "sp-backup-copy"])
        # the completed installer's initial ADDED event is admitted by its recorded UID, a stranger is not
        pg = {"sp-identity-pg-1": "u1"}
        self.assertEqual(lib.evaluate_watch(evs, {"u-copy", "u-inst"}, "sp-identity-pg-1", pg, True, True, healthy), [])
        self.assertEqual(lib.evaluate_watch(evs, {"u-copy"}, "sp-identity-pg-1", pg, True, True, healthy), ["transient-writer"])

    def test_error_event_truncated_line_and_dead_stream_are_unhealthy(self):
        for tail, lines in (("exec sleep 30", [self.ev("ADDED", "a", "u"), '{"type":"ERROR","object":{}}']),
                            ("printf '{\\\"type\\\":'; exec sleep 30", [self.ev("ADDED", "a", "u")]),
                            ("exit 0", [self.ev("ADDED", "a", "u")])):
            ok, events, healthy = self.run_watch(lines, tail=tail, wait=lambda e: False)
            self.assertFalse(ok)
            self.assertFalse(healthy, (tail, lines))

    def test_a_stream_that_never_synchronises_times_out(self):
        w = watch.Watch(["sh", "-c", "exec sleep 30"])
        w.start()
        self.assertFalse(w.wait_for(lambda e: True, 1))
        w.stop()


class CliEndToEndTests(unittest.TestCase):
    """The real cli driven against a stateful, STRICT fake kubectl: baseline, derived stop revisions, the two-sample
    preflight, cluster and kubeconfig binding, exclusive creation, the authorization arguments, and the ordering of the
    drill stages. No cluster is touched."""

    SHA0, SHA1, SHA2 = "0" * 40, "1" * 40, "2" * 40

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        stub = bindir / "kubectl"
        stub.write_text("#!/bin/sh\nexec %s %s \"$@\"\n" % (sys.executable, REPO / "scripts/tests/kubectl_stub.py"))
        stub.chmod(0o755)
        self.state_path = self.tmp / "stub.json"
        dep = lambda name, extra=None: {"metadata": {"name": name, "generation": 3}, "spec": dict({"replicas": 1}, **(extra or {})),  # noqa: E731
                                        "status": {"observedGeneration": 3, "replicas": 1, "readyReplicas": 1, "updatedReplicas": 1}}
        app_dep = dep("specpulse-hosted", {"template": {"metadata": {"annotations": {"ailab.io/config-revision": "r1"}}}})
        self.state = {
            "context": "admin@ai", "cluster_id": "cid", "namespaces": {}, "can_i": {}, "drill_pod_uid": "uid-Pod-sp-restore-drill-drill",
            "resources": {
                "deployments": {"items": [app_dep, dep("identity")]},
                "pods": {"metadata": {"resourceVersion": "9"}, "items": [
                    self.pod("specpulse-hosted-a", [("web", "a"), ("provision", "a")], ("ReplicaSet", "rs", "rs-uid"), ann={"ailab.io/config-revision": "r1"}),
                    self.pod("identity-a", [("keycloak", "b")], ("ReplicaSet", "rs2", "rs2-uid")),
                    self.pod("sp-identity-pg-1", [("postgres", "c")], ("Cluster", "sp-identity-pg", "cl-uid"), labels={"cnpg.io/cluster": "sp-identity-pg"}),
                    self.pod("install-r1-x", [("install", "a")], ("Job", "install-r1", "job-uid"), phase="Succeeded")]},
                "pvc": {"items": [{"metadata": {"name": n, "uid": "pvc-" + n}, "spec": {"volumeName": "pv-" + n}, "status": {"phase": "Bound"}}
                                  for n in ("control", "customers")]},
                "pv": {"items": [{"metadata": {"name": "pv-" + n, "uid": "pvu-" + n}, "spec": {"claimRef": {"uid": "pvc-" + n}}}
                                 for n in ("control", "customers")]},
                "volumeattachments": {"items": []},
                "flux": {"items": [{"metadata": {"name": ks}, "status": {"lastAppliedRevision": "main@sha1:" + self.SHA0}}
                                   for ks in lib.FLUX_KUSTOMIZATIONS]},
                "cnpg": {"metadata": {"uid": "cl-uid", "resourceVersion": "5"},
                         "status": {"currentPrimary": "sp-identity-pg-1", "targetPrimary": "sp-identity-pg-1"}},
                "jobs": {"items": [{"metadata": {"name": "install-r1", "uid": "job-uid"},
                                    "status": {"conditions": [{"type": "Complete", "status": "True"}]}}]},
                "nodes": {"items": [{"status": {"allocatable": {"memory": "64Gi", "ephemeral-storage": "400Gi"}}, "spec": {}}]},
                "cronjobs": {"items": []},
            },
        }
        self.save()
        self.env = dict(os.environ, PATH="%s:%s" % (bindir, os.environ["PATH"]), SP_STUB_STATE=str(self.state_path),
                        SP_STATE=str(self.tmp / "state"), SP_EXPECTED_CLUSTER="cid", SP_PREFLIGHT_GAP="0",
                        SP_DRILL_POD_UID="uid-Pod-sp-restore-drill-drill")

    def pod(self, name, containers, owner, labels=None, phase="Running", ann=None):
        return {"metadata": {"uid": "u-" + name, "name": name, "labels": labels or {}, "annotations": ann or {},
                             "ownerReferences": [{"kind": owner[0], "name": owner[1], "uid": owner[2]}]},
                "status": {"phase": phase, "conditions": [{"type": "Ready", "status": "True"}],
                           "containerStatuses": [{"name": c, "imageID": "docker-pullable://img/%s@sha256:%s" % (c, d * 64)} for c, d in containers]},
                "spec": {"nodeName": "n1", "volumes": []}}

    def save(self):
        import json
        self.state_path.write_text(json.dumps(self.state))

    def reload(self):
        import json
        return json.loads(self.state_path.read_text())

    def cli(self, *argv, stdin="", env=None):
        import subprocess
        code = ("import sys; sys.path.insert(0, %r); from specpulse_backup import cli; cli.RUN_DIR = cli.pathlib.Path(%r); "
                "cli.STATE = cli.pathlib.Path(%r); sys.exit(cli.main(sys.argv[1:]))" % (str(PKG.parent), str(self.tmp / "run"), str(self.tmp / "state")))
        res = subprocess.run([sys.executable, "-c", code, *argv], input=stdin, capture_output=True, text=True,
                             env=dict(self.env, **(env or {})))
        return res.returncode, res.stdout.strip().splitlines()

    def baseline(self, *extra):
        job = "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: install-r1\n"
        return self.cli("baseline", *extra, stdin=job)

    def stop(self):
        f1, f2 = lib.STOP_FILES
        d = lambda f: ":100644 100644 %s %s M\t%s\n%s--- a/%s\n+++ b/%s\n@@ -1 +1 @@\n-  replicas: 1\n+  replicas: 0\n" % (  # noqa: E731
            "a" * 40, "b" * 40, f, lib.PATCH_MARK, f, f)
        st = self.reload()
        for item in st["resources"]["deployments"]["items"]:
            item["spec"]["replicas"] = 0
        st["resources"]["pods"]["items"] = [p for p in st["resources"]["pods"]["items"] if p["metadata"]["name"] in ("sp-identity-pg-1", "install-r1-x")]
        for item in st["resources"]["flux"]["items"]:
            item["status"]["lastAppliedRevision"] = "main@sha1:" + self.SHA2
        self.state = st
        self.save()
        return self.cli("stopped", self.SHA0, self.SHA1, self.SHA2, stdin=d(f1) + "\n=====\n" + d(f2))

    def test_baseline_stop_check_happy_path_then_a_late_writer_fails(self):
        self.assertEqual(self.baseline(), (0, ["PASS baseline-recorded"]))
        self.assertEqual(self.baseline()[1][0].split()[0], "FAIL")  # a run in progress is never silently superseded
        self.assertEqual(self.cli("clock-start"), (0, ["PASS clock-started"]))
        self.assertEqual(self.cli("clock-start")[1], ["FAIL clock-already-started"])  # never silently reset
        self.assertEqual(self.cli("check")[1], ["FAIL stopped-revisions-not-derived"])  # nothing derived yet
        self.assertEqual(self.stop(), (0, ["PASS stop-commits-derived"]))
        self.assertEqual(self.cli("check"), (0, ["PASS quiesced"]))
        late = self.pod("specpulse-hosted-late", [("web", "a")], ("ReplicaSet", "rs", "rs-uid"))
        late["spec"]["volumes"] = [{"persistentVolumeClaim": {"claimName": "customers"}}]
        self.state["resources"]["pods"]["items"].append(late)
        self.save()
        rc, out = self.cli("check")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL writer-names-claim", out)
        self.assertIn("FAIL unexpected-pod", out)

    def test_baseline_refuses_an_incomplete_or_rolling_stack(self):
        for mutate, code in (
                (lambda st: st["resources"]["pods"]["items"][0]["status"]["containerStatuses"].pop(1), "running-stack-incomplete"),
                (lambda st: st["resources"]["deployments"]["items"][1]["status"].update(updatedReplicas=0), "rollout-not-settled:identity"),
                (lambda st: st["resources"]["pods"]["items"][1]["status"].update(conditions=[]), "pod-not-ready"),
                (lambda st: st["resources"]["pods"]["items"][0]["metadata"]["annotations"].update({"ailab.io/config-revision": "old"}), "config-revision-mismatch"),
                (lambda st: st["resources"]["jobs"]["items"][0]["status"].update(conditions=[]), "installer-not-complete"),
                (lambda st: st["resources"]["pvc"]["items"][0]["status"].update(phase="Pending"), "claims-not-bound")):
            self.setUp()
            mutate(self.state)
            self.save()
            rc, out = self.baseline()
            self.assertEqual(rc, 1, code)
            self.assertIn("FAIL " + code, out)

    def test_stopped_refuses_a_diff_that_changes_more_than_replicas(self):
        self.baseline()
        f1, f2 = lib.STOP_FILES
        bad = "--- a/%s\n+++ b/%s\n-  replicas: 1\n+  replicas: 0\n+  image: other\n" % (f1, f1)
        rc, out = self.cli("stopped", self.SHA0, self.SHA1, self.SHA2, stdin=bad + "\n=====\n" + bad)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL first-stop-not-app-replicas-only", out)
        self.assertEqual(self.cli("stopped", self.SHA1, self.SHA1, self.SHA2, stdin="")[1], ["FAIL diff-base-is-not-the-recorded-baseline"])

    def test_wrong_cluster_and_insecure_kubeconfig_are_refused_before_anything_is_read(self):
        self.env["SP_EXPECTED_CLUSTER"] = "someone-else"
        self.assertEqual(self.baseline()[1], ["FAIL wrong-cluster"])
        calls = self.reload()["calls"]
        self.assertTrue(all("kube-system" in c or "config" in c for c in calls), calls)
        self.setUp()
        self.state["kubeconfig"] = {"clusters": [{"cluster": {"server": "https://x", "insecure-skip-tls-verify": True}}]}
        self.save()
        self.assertEqual(self.baseline()[1], ["FAIL kubeconfig-tls-verification-disabled"])
        self.assertFalse(any("get" in c and "kube-system" in c for c in self.reload()["calls"]))  # refused BEFORE contacting the API

    def test_drill_down_distinguishes_absent_from_unreadable_and_foreign(self):
        self.state["resources"]["pv"] = {"items": []}
        self.save()
        self.assertEqual(self.cli("drill-down"), (0, ["PASS drill-down", "PASS no-pv-left"]))
        self.state["namespaces"]["sp-restore-drill"] = "ERROR"
        self.save()
        self.assertEqual(self.cli("drill-down")[1], ["FAIL namespace-state-unknown"])  # a failed GET is not absence
        self.state["namespaces"]["sp-restore-drill"] = "some-uid"
        self.save()
        self.assertEqual(self.cli("drill-down")[1], ["FAIL namespace-of-another-run"])  # no record of creating it
        self.assertFalse(any("delete" in c for c in self.reload().get("calls", [])))
        self.state["namespaces"]["sp-restore-drill"] = None
        self.state["resources"]["pv"] = {"items": [{"metadata": {"uid": "pv-uid"}, "spec": {"claimRef": {"namespace": "sp-restore-drill", "name": "x"},
                                                                                           "csi": {"volumeHandle": "h"}}}]}
        self.save()
        rc, out = self.cli("drill-down")  # storage left behind is REPORTED, never deleted
        self.assertEqual(rc, 1)
        self.assertTrue(out[0].startswith("FAIL storage-left"))

    def test_the_exec_subresource_is_what_the_credential_check_asks_about(self):
        self.state["context"] = "drill"
        self.state["can_i"] = {"sp-restore-drill": "yes", "specpulse-hosted": "no"}
        self.save()
        self.assertEqual(self.cli("drill-access"), (0, ["PASS token-scope"]))
        asked = [c for c in self.reload()["calls"] if "can-i" in c]
        self.assertEqual(len(asked), 2)
        for call in asked:
            self.assertEqual(call[call.index("can-i"):call.index("can-i") + 5], ["can-i", "create", "pods", "--subresource=exec", "-n"])
        self.state["can_i"] = {"sp-restore-drill": "yes", "specpulse-hosted": "yes"}
        self.save()
        self.assertIn("FAIL live-exec-not-forbidden", self.cli("drill-access")[1])
        self.state["can_i"] = {"sp-restore-drill": "yes"}  # ambiguous (empty) answer for the live namespace
        self.save()
        self.assertIn("FAIL live-exec-not-forbidden", self.cli("drill-access")[1])
        self.state["can_i"] = {"specpulse-hosted": "no"}  # drill exec NOT allowed
        self.save()
        self.assertIn("FAIL drill-exec-not-allowed", self.cli("drill-access")[1])

    def test_the_data_client_refuses_a_pod_that_is_not_the_one_this_run_created(self):
        self.state["context"] = "drill"
        self.state["drill_pod_uid"] = "someone-elses"
        self.save()
        self.cli("drill-manifest", "20261214T101500Z", stdin="{}", env={"SP_MANIFEST_TMP": str(self.tmp / "m.json")})
        for cmd in (("drill-verify", "inventory"), ("drill-secret", "root"), ("drill-feed", "pg")):
            self.assertEqual(self.cli(*cmd, env={"SP_MANIFEST_TMP": str(self.tmp / "m.json")})[1], ["FAIL drill-pod-of-another-run"], cmd)
        self.assertFalse(any("exec" in c for c in self.reload()["calls"]))  # nothing was sent anywhere
        self.state["drill_pod_uid"] = ""
        self.save()
        self.assertEqual(self.cli("drill-verify", "inventory", env={"SP_DRILL_POD_UID": ""})[1], ["FAIL drill-pod-uid-not-set"])

    def drill_manifest_env(self):
        m = good_manifest()
        path = self.tmp / "m.json"
        import json
        path.write_text(json.dumps(m))
        return {"SP_MANIFEST_TMP": str(path)}

    def test_a_failed_drill_stage_stops_every_later_gate(self):
        self.state["context"] = "drill"
        self.save()
        env = self.drill_manifest_env()
        # no earlier stage left its marker: the keycloak gate refuses and never touches /gate/keycloak
        self.state["exec_rc"] = {"/gate/ok-pg": 1}
        self.save()
        rc, out = self.cli("drill-verify", "keycloak", env=env)
        self.assertEqual((rc, out), (1, ["FAIL previous-stage-not-passed:pg"]))
        self.assertFalse(any("touch" in " ".join(c) and "/gate/keycloak" in " ".join(c) for c in self.reload()["calls"]))
        # the app stage after a keycloak that never became ready: no release, no verdict read
        self.state["exec_rc"] = {"/gate/ok-keycloak-ready": 1}
        self.save()
        rc, out = self.cli("drill-verify", "app", env=env)
        self.assertEqual((rc, out), (1, ["FAIL previous-stage-not-passed:keycloak-ready"]))
        calls = [" ".join(c) for c in self.reload()["calls"]]
        self.assertFalse(any("/gate/app" in c and "touch" in c for c in calls))

    def test_the_app_verdict_needs_a_successful_exec_and_a_pass_byte_string(self):
        self.state["context"] = "drill"
        env = self.drill_manifest_env()
        self.state["exec_out"] = {"cat /gate/app-health": "PASS"}
        self.state["exec_rc"] = {"cat /gate/app-health": 1}  # the exec FAILED although it carried valid output
        self.save()
        rc, out = self.cli("drill-verify", "app", env=dict(env, SP_STAGE_LIMIT="60"))
        self.assertEqual(rc, 1)
        self.assertIn("FAIL app-health", out)
        self.state["exec_rc"] = {}
        self.save()
        rc, out = self.cli("drill-verify", "app", env=env)
        self.assertEqual(rc, 0, out)

    def test_exclusive_creation_refuses_an_existing_namespace_and_never_adopts_it(self):
        self.state["existing"] = {"Namespace//sp-restore-drill": "foreign-uid"}
        self.save()
        import json
        m = good_manifest()
        stamp = m["stamp"]
        rb = self.tmp / "state" / "readback" / stamp
        rb.mkdir(parents=True)
        for n in ("manifest.age", "pg.age", "control.age", "customers.age", "COMPLETE"):
            (rb / n).write_bytes(b"x")
        import hashlib
        for n in m["artifacts"]:
            m["artifacts"][n].update(bytes=1, sha256=hashlib.sha256(b"x").hexdigest())
        m["baseline"]["cluster"] = "cid"
        rc, out = self.cli("drill-up", stamp, stdin=json.dumps(m))
        self.assertEqual((rc, out), (1, ["PASS source-cluster-current", "FAIL drill-namespace-exists"]))
        self.assertEqual(self.reload().get("created", []), [])  # nothing of ours was created, nothing deleted
        self.assertFalse(any("delete" in c for c in self.reload()["calls"]))

    def test_a_set_from_a_rebuilt_cluster_is_drilled_only_when_an_owner_commit_lists_its_uid(self):
        """Finding: after a rebuild (new kube-system UID) no pre-rebuild set could ever be drilled."""
        self.state["existing"] = {"Namespace//sp-restore-drill": "foreign-uid"}  # the run stops at the next gate after the cluster check
        self.save()
        import hashlib
        import json
        m = good_manifest()
        rb = self.tmp / "state" / "readback" / m["stamp"]
        rb.mkdir(parents=True)
        for n in ("manifest.age", "pg.age", "control.age", "customers.age", "COMPLETE"):
            (rb / n).write_bytes(b"x")
        for n in m["artifacts"]:
            m["artifacts"][n].update(bytes=1, sha256=hashlib.sha256(b"x").hexdigest())
        m["baseline"]["cluster"] = "old-cluster-uid-0001"
        # refuse: the manifest's cluster is neither the current one nor listed
        self.assertEqual(self.cli("drill-up", m["stamp"], stdin=json.dumps(m)), (1, ["FAIL manifest-cluster-mismatch"]))
        self.env["SP_ACCEPTED_SOURCE_CLUSTERS"] = "another-cluster-uid-9,third-cluster-uid-8"
        self.assertEqual(self.cli("drill-up", m["stamp"], stdin=json.dumps(m)), (1, ["FAIL manifest-cluster-mismatch"]))
        # accept: listed by an owner commit; the PASS line names which, and the drill goes on to the next gate
        self.env["SP_ACCEPTED_SOURCE_CLUSTERS"] = "another-cluster-uid-9,old-cluster-uid-0001"
        self.assertEqual(self.cli("drill-up", m["stamp"], stdin=json.dumps(m)),
                         (1, ["PASS source-cluster-accepted:old-cluster-uid-0001", "FAIL drill-namespace-exists"]))
        # a malformed list is refused whole, never guessed at
        self.env["SP_ACCEPTED_SOURCE_CLUSTERS"] = "ok-cluster-uid-0001,not a uid!"
        self.assertEqual(self.cli("drill-up", m["stamp"], stdin=json.dumps(m)), (1, ["FAIL accepted-source-clusters-malformed"]))
        self.assertEqual(lib.parse_accepted_clusters("# c\nold-cluster-uid-0001  # rebuilt 2026\n\n"), ["old-cluster-uid-0001"])
        self.assertIsNone(lib.parse_accepted_clusters("short"))

    def test_the_wrapper_passes_the_committed_accepted_cluster_ids_to_the_tooling(self):
        text = (REPO / "scripts/specpulse-backup.sh").read_text()
        self.assertIn('ACCEPTED_FILE="$REPO/$LAYERS/backup/accepted-source-cluster-ids"', text)
        self.assertIn('-e "SP_ACCEPTED_SOURCE_CLUSTERS=$accepted"', text)
        book = (REPO / "docs/runbooks/specpulse-hosted.md").read_text()
        dr = book[book.index("**Disaster recovery"):]
        self.assertIn("accepted-source-cluster-ids", dr[:dr.index("2. Prepare a reviewed RECOVERY")])

    def test_drill_pod_gets_its_uid_recorded_and_is_checked_before_a_token_is_issued(self):
        self.state["resources"]["nodes"] = {"items": [{"status": {"allocatable": {"memory": "4Mi", "ephemeral-storage": "1Gi"}}, "spec": {}}]}
        self.save()
        import json
        m = good_manifest()
        rb = self.tmp / "state" / "readback" / m["stamp"]
        rb.mkdir(parents=True)
        import hashlib
        for n in ("manifest.age", "pg.age", "control.age", "customers.age", "COMPLETE"):
            (rb / n).write_bytes(b"x")
        for n in m["artifacts"]:
            m["artifacts"][n].update(bytes=1, sha256=hashlib.sha256(b"x").hexdigest())
        # nothing fits the drill pod: refused BEFORE anything is created
        rc, out = self.cli("drill-up", m["stamp"], stdin=json.dumps(m))
        self.assertEqual((rc, out), (1, ["PASS source-cluster-current", "FAIL no-node-fits-the-drill-pod"]))
        self.assertEqual(self.reload().get("created", []), [])
        # a token request for a run whose pod UID differs is refused
        self.setUp()
        (self.tmp / "run").mkdir(parents=True, exist_ok=True)
        (self.tmp / "run" / "drill.json").write_text(json.dumps({"run": "r", "namespace_uid": "ns1", "pod_uid": "pod1", "cluster": "cid"}))
        self.state["namespaces"]["sp-restore-drill"] = "ns1"
        self.state["resources"]["pods"]["items"].append({"metadata": {"name": "drill", "uid": "other", "annotations": {"ailab.io/backup-run": "r"}}, "status": {}, "spec": {}})
        self.save()
        self.assertEqual(self.cli("drill-token")[1], ["FAIL drill-pod-of-another-run"])

    def test_the_drill_kubeconfig_is_flattened_and_an_empty_ca_is_refused(self):
        """Finding: `config view --minify --raw` does not inline `certificate-authority: <file>`; the data client got no CA."""
        import json
        (self.tmp / "run").mkdir(parents=True, exist_ok=True)
        (self.tmp / "run" / "drill.json").write_text(json.dumps({"run": "r", "namespace_uid": "ns1", "pod_uid": "pod1", "cluster": "cid"}))
        self.state["namespaces"]["sp-restore-drill"] = "ns1"
        self.state["resources"]["pods"]["items"].append({"metadata": {"name": "drill", "uid": "pod1", "annotations": {"ailab.io/backup-run": "r"}}, "status": {}, "spec": {}})
        self.state["raw_view"] = {"server": "https://10.0.0.1:6443", "certificate-authority-data": "Q0FEQVRB"}
        self.save()
        rc, out = self.cli("drill-token")
        text = "\n".join(out)
        self.assertEqual(rc, 0, out)
        self.assertIn("certificate-authority-data: Q0FEQVRB", text)
        self.assertIn("token: stub-token", text)
        views = [c for c in self.reload()["calls"] if c[2:4] == ["config", "view"] and "--raw" in c]
        self.assertTrue(views and all("--flatten" in c for c in views), views)
        # an empty CA (no data and nothing to flatten) is refused with its own code and no credential is printed
        self.state["raw_view"] = {"server": "https://10.0.0.1:6443", "certificate-authority-data": ""}
        self.save()
        rc, out = self.cli("drill-token")
        self.assertEqual((rc, out), (1, ["FAIL drill-ca-empty"]))

    def test_two_consecutive_backup_cycles_with_finalize_and_no_orphaned_drill(self):
        import copy as _copy
        pristine = _copy.deepcopy(self.reload()["resources"])
        self.assertEqual(self.baseline()[0], 0)
        self.cli("clock-start")
        self.assertEqual(self.stop()[0], 0)
        self.assertEqual(self.cli("check")[0], 0)
        # a second baseline while the cycle is open is refused with a hint that names the supported path
        rc, out = self.baseline()
        self.assertEqual(rc, 1)
        self.assertIn("sp-backup-finalize", out[0])
        # a capture is active (copy.json) or a drill is (drill.json): finalize and --supersede refuse and unlink NOTHING
        run = self.tmp / "run"
        for marker, code in (("copy.json", "FAIL capture-active"), ("drill.json", "FAIL drill-active")):
            (run / marker).write_text("{}")
            self.assertTrue(self.cli("finalize")[1][0].startswith(code), marker)
            self.assertTrue(self.baseline("--supersede")[1][0].startswith(code), marker)
            self.assertTrue((run / marker).exists() and (run / "baseline.json").exists())
            (run / marker).unlink()
        # the cluster says a drill namespace exists although no record does: also refused
        self.state["namespaces"]["sp-restore-drill"] = "some-uid"
        self.save()
        self.assertEqual(self.cli("finalize")[1], ["FAIL drill-namespace-present-or-unknown"])
        self.state["namespaces"]["sp-restore-drill"] = None
        self.save()
        self.assertEqual(self.cli("finalize"), (0, ["PASS cycle-finalized"]))
        self.assertFalse((run / "baseline.json").exists())
        self.assertEqual(self.cli("finalize")[1], ["FAIL no-cycle-to-finalize"])
        # cycle two: the running stack is back, a fresh baseline, stop, check and finalize all work again
        self.state = self.reload()
        self.state["resources"] = pristine
        self.save()
        self.assertEqual(self.baseline()[0], 0)
        self.cli("clock-start")
        self.assertEqual(self.stop()[0], 0)
        self.assertEqual(self.cli("check")[0], 0)
        self.assertEqual(self.cli("finalize")[0], 0)
        self.assertEqual(len(list((run / "archive").iterdir())), 2)

    def test_a_killed_capture_is_recovered_after_its_cluster_resources_are_gone_then_a_new_cycle_works(self):
        import json
        import signal
        import subprocess
        import time
        pristine = __import__("copy").deepcopy(self.reload()["resources"])
        self.assertEqual(self.baseline()[0], 0)
        self.cli("clock-start")
        self.assertEqual(self.stop()[0], 0)
        # a REAL capture-lock holder killed with SIGKILL leaves .lock behind for good
        sets = self.tmp / "state" / "sets"
        sets.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import sys,time; sys.path.insert(0, %r); from specpulse_backup import capture\n"
                                   "lk = capture.SetLock(%r); lk.__enter__(); print(lk.token, flush=True); time.sleep(60)"
                                   % (str(PKG.parent), str(sets))], stdout=subprocess.PIPE, text=True)
        token = holder.stdout.readline().strip()
        holder.send_signal(signal.SIGKILL)
        holder.wait()
        self.assertTrue((sets / ".lock").exists())
        (sets / ".staging-20261214T101500Z").mkdir()
        (sets / ".staging-20261214T101500Z" / "pg.age").write_bytes(b"partial")
        (self.tmp / "run" / "copy.json").write_text(json.dumps({"capture_id": token, "pod_uid": "u-copy", "netpol_uid": "u-np", "pvs": []}))
        with self.assertRaises(lib.Refusal):
            with capture.SetLock(sets):
                pass
        self.assertEqual(self.cli("finalize")[1][0][:12], "FAIL capture")
        # the cluster still shows the copy pod: recovery refuses and removes nothing
        st = self.reload()
        st["resources"]["pods"]["items"].append({"metadata": {"name": "sp-backup-copy", "uid": "u-copy"}, "status": {}, "spec": {}})
        st["resources"]["networkpolicies"] = {"items": [{"metadata": {"name": "sp-backup-copy-deny", "uid": "u-np"}}]}
        self.state = st
        self.save()
        self.assertEqual(self.cli("recover-capture")[1], ["FAIL copy-pod-still-present-or-unknown"])
        self.assertTrue((sets / ".lock").exists() and (self.tmp / "run" / "copy.json").exists())
        st["resources"]["pods"]["items"] = [p for p in st["resources"]["pods"]["items"] if p["metadata"]["name"] != "sp-backup-copy"]
        self.save()
        self.assertEqual(self.cli("recover-capture")[1], ["FAIL copy-netpol-still-present-or-unknown"])
        st["resources"]["networkpolicies"] = {"items": []}
        self.save()
        # records of two different captures are never guessed at
        (self.tmp / "run" / "copy.json").write_text(json.dumps({"capture_id": "someone-else"}))
        self.assertEqual(self.cli("recover-capture")[1], ["FAIL capture-records-disagree"])
        (self.tmp / "run" / "copy.json").write_text(json.dumps({"capture_id": token, "pod_uid": "u-copy", "netpol_uid": "u-np", "pvs": []}))
        self.assertEqual(self.cli("recover-capture"), (0, ["PASS capture-records-cleared"]))
        self.assertFalse((sets / ".lock").exists() or (self.tmp / "run" / "copy.json").exists() or (sets / ".staging-20261214T101500Z").exists())
        self.assertEqual(self.cli("recover-capture")[1], ["FAIL no-capture-records"])
        # and a new cycle runs: finalize, then baseline again, then the capture lock can be taken again
        self.assertEqual(self.cli("finalize")[0], 0)
        self.state = self.reload()
        self.state["resources"] = pristine
        self.save()
        self.assertEqual(self.baseline()[0], 0)
        with capture.SetLock(sets):
            pass

    def test_supersede_finalizes_first_and_keeps_a_live_drill_record(self):
        self.assertEqual(self.baseline()[0], 0)
        run = self.tmp / "run"
        (run / "drill.json").write_text('{"namespace_uid": "u"}')
        self.assertTrue(self.baseline("--supersede")[1][0].startswith("FAIL drill-active"))
        self.assertEqual((run / "drill.json").read_text(), '{"namespace_uid": "u"}')  # drill ownership is never orphaned
        (run / "drill.json").unlink()
        self.assertEqual(self.baseline("--supersede"), (0, ["PASS baseline-recorded"]))

    def test_an_absent_app_health_file_is_pending_not_broken(self):
        self.state["context"] = "drill"
        env = self.drill_manifest_env()
        env["SP_POLL_SECONDS"] = "0"
        self.state["exec_seq"] = {"app-health ]": ["PENDING"] * 6 + ["PASS"]}
        self.save()
        rc, out = self.cli("drill-verify", "app", env=env)
        self.assertEqual(rc, 0, out)  # six pending polls (more than the three failures that used to abort it) then PASS
        self.assertIn("PASS app-health", out)
        # pending forever is a timeout failure, not a pass; a verdict FAIL fails; real exec failures abort quickly
        self.state["exec_seq"] = {"app-health ]": ["FAIL"]}
        self.state["exec_rc"] = {}
        self.save()
        self.assertEqual(self.cli("drill-verify", "app", env=env)[0], 1)

    def test_the_copy_deny_policy_is_deleted_by_uid(self):
        import subprocess
        code = ("import sys; sys.path.insert(0, %r); from specpulse_backup import cli, kube; cli.RUN_DIR = cli.pathlib.Path(%r); "
                "k = kube.Kube(context='admin@ai'); print(cli.drop_netpol(k, 'np-uid'), cli.drop_netpol(k, None))"
                % (str(PKG.parent), str(self.tmp / "run")))
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env)
        self.assertEqual(res.stdout.strip(), "True True", res.stderr)
        deleted = self.reload().get("deleted", [])
        self.assertEqual(len(deleted), 1)  # only the policy THIS run created, and only when a UID was recorded
        self.assertIn("networkpolicies/sp-backup-copy-deny", deleted[0])
        text = (PKG / "cli.py").read_text()
        self.assertIn('run["netpol_uid"] = create_exclusive(k, netpol_text, NS)', text)  # exclusive create records the UID
        self.assertIn('drop_netpol(k, run["netpol_uid"])', text)  # and the finally removes it


@unittest.skipUnless(have("bash"), "bash is needed for the wrapper tests")
class WrapperClipboardTests(unittest.TestCase):
    """The clipboard handling of the production wrapper, run with stand-in clipboard functions."""
    WRAP = str(REPO / "scripts/specpulse-backup.sh")

    def run_sh(self, body, state_dir=None):
        import subprocess
        script = ("set -uo pipefail\nexport SP_BACKUP_SOURCE_ONLY=1 SP_REPO=%s\n. %s\n%s\n" % (REPO, self.WRAP, body))
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=dict(os.environ))
        return res.returncode, res.stdout, res.stderr

    def test_the_decryptor_spool_and_the_data_client_tmp_are_sized_from_the_data(self):
        """Finding: a 1 GiB spool refused any artifact at or above it, and the data client's /tmp was a fixed 64 MiB."""
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            small = pathlib.Path(t) / "small"
            small.mkdir()
            (small / "pg.age").write_bytes(b"x" * 10)
            big = pathlib.Path(t) / "big"
            big.mkdir()
            with open(big / "customers.age", "wb") as f:
                f.truncate(3 * 2**30)  # sparse: a 3 GiB ciphertext
            (big / "pg.age").write_bytes(b"x")
            rc, out, err = self.run_sh("spool_mib_for %s; spool_mib_for %s; spool_mib_for /nonexistent" % (small, big))
            self.assertEqual(out.split(), ["256", "3136", "256"], err)
        rc, out, _ = self.run_sh('hygiene; echo "${HYGIENE[*]}"; TMP_MIB=300; hygiene; echo "${HYGIENE[*]}"')
        first, second = out.strip().splitlines()
        self.assertIn("/tmp:rw,noexec,nosuid,size=64m", first)
        self.assertIn("/tmp:rw,noexec,nosuid,size=300m", second)
        text = (REPO / "scripts/specpulse-backup.sh").read_text()
        self.assertIn('SP_SPOOL_MIB="${SP_SPOOL_MIB:-$(spool_mib_for "$src")}"', text)
        self.assertLess(text.index("spool_mib_for \"$src\""), text.index("start_decryptor\n            # The manifest"))

    def test_the_runbook_and_recipes_match_the_cli(self):
        """Findings: `just sp-backup-baseline` could not pass --supersede; the stranded-pod procedure named neither marker."""
        just = (REPO / "justfile").read_text()
        self.assertIn("sp-backup-baseline-supersede:\n    bash scripts/specpulse-backup.sh baseline --supersede", just)
        book = (REPO / "docs/runbooks/specpulse-hosted.md").read_text()
        stranded = book[book.index("A stranded copy pod"):book.index("**Ending a cycle.**")]
        self.assertIn("sets/.lock", stranded)
        self.assertIn("run/copy.json", stranded)
        self.assertIn("SP_SPOOL_MIB", book)
        self.assertIn("just sp-backup-baseline-supersede", book)

    def test_an_unreadable_clipboard_is_never_reported_empty(self):
        rc, out, _ = self.run_sh("clip_get() { return 7; }\nclip_is_empty && echo EMPTY || echo NOT-EMPTY-$?")
        self.assertIn("NOT-EMPTY-2", out)  # unreadable is its own failure, not "empty"
        rc, out, _ = self.run_sh("clip_get() { printf ' \\n'; }\nclip_is_empty && echo EMPTY")
        self.assertIn("EMPTY", out)

    def test_clip_take_clears_at_once_normalises_crlf_and_refuses_empty_or_unreadable(self):
        body = ('CLIP=$(mktemp); printf "AK\\r\\nSK" > "$CLIP"\n'
                'clip_get() { cat "$CLIP"; }\nclip_set() { cat > "$CLIP"; }\nclip_clear() { : > "$CLIP"; }\n'
                'clip_take v && echo "rc=0" || echo "rc=$?"; printf "%s" "$v" | od -c | head -2; echo "left=$(wc -c < "$CLIP" | tr -d " ")"')
        rc, out, _ = self.run_sh(body)
        self.assertIn("rc=0", out)
        self.assertIn("left=0", out)
        self.assertNotIn("\\r", out)  # CRLF removed, no final newline needed
        rc, out, err = self.run_sh('clip_get() { return 1; }\nclip_take v && echo "rc=0" || echo "rc=$?"')
        self.assertIn("rc=1", out)
        self.assertIn("FAIL clipboard-unreadable", err)
        rc, out, err = self.run_sh('clip_get() { printf "  "; }\nclip_clear() { :; }\nclip_take v && echo "rc=0" || echo "rc=$?"')
        self.assertIn("rc=1", out)
        # a clear that does not take (the clipboard still holds the secret) is a failure
        rc, out, err = self.run_sh('clip_get() { printf "secret"; }\nclip_clear() { :; }\nclip_take v && echo "rc=0" || echo "rc=$?"')
        self.assertIn("FAIL clipboard-not-cleared", err)

    def test_the_cleanup_trap_is_armed_before_any_credential_bearing_step(self):
        text = pathlib.Path(self.WRAP).read_text()
        for role, first_use in (("keygen", "run_keygen |"), ("upload", "clip_take"), ("drill", "start_decryptor"), ("keycheck", "start_decryptor")):
            body = re.search(r"\n  %s\)(.*?)(?=\n  [a-z-]+\) )" % role, text, re.S).group(1)
            self.assertIn("cred_trap", body, role)
            self.assertLess(body.index("cred_trap"), body.index(first_use), role)
            if "clipboard_guard" in body:
                self.assertLess(body.index("cred_trap"), body.index("clipboard_guard"), role)
        self.assertIn("trap 'clip_clear; cleanup_run' EXIT", text)
        self.assertIn("trap 'exit 130' INT TERM HUP", text)

    def test_a_second_run_is_refused_and_only_recorded_containers_are_removed(self):
        import tempfile
        tmp = tempfile.mkdtemp(prefix="sp25lock-")
        self.addCleanup(shutil.rmtree, tmp, True)
        body = ('docker() { echo "Error: No such object: $2" >&2; return 1; }\nSTATE=%s; acquire_run_lock && echo FIRST-OK\nacquire_run_lock && echo SECOND-OK || echo SECOND-REFUSED\n'
                'cat "$STATE/run.lock/containers"; release_run_lock; acquire_run_lock && echo AFTER-RELEASE-OK' % tmp)
        rc, out, err = self.run_sh(body)
        self.assertIn("FIRST-OK", out)
        self.assertIn("SECOND-REFUSED", out)
        self.assertNotIn("SECOND-OK", out)
        self.assertIn("AFTER-RELEASE-OK", out)
        self.assertIn("sp-dec-", out)
        self.assertIn("sp-dc-", out)
        self.assertIn("run-in-progress", err)


@unittest.skipUnless(have("bash"), "bash is needed for the wrapper tests")
class WrapperLockAndKeygenTests(unittest.TestCase):
    WRAP = str(REPO / "scripts/specpulse-backup.sh")

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25wrap-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "docker.log"
        self.clip = self.tmp / "clip"
        self.clip.write_text("")
        (self.bin / "docker").write_text(
            "#!/bin/sh\necho \"${SP_TEST_TAG:-}: $@\" >> %s\nsleep 0.05\ncase \"$1\" in run) case \" $* \" in *\" -i \"*) cat >/dev/null;; esac  # docker -i drains stdin\n case \"$*\" in *keygen*) echo AGE-SECRET-KEY-X; echo 'Public key: age1abc' >&2;; "
            "*) echo 'PASS drill-down'; echo 'PASS no-pv-left';; esac;; esac\nexit 0\n" % self.log)
        (self.bin / "xclip").write_text(
            "#!/bin/sh\ncase \"$*\" in *-o*) cat %s;; *) cat > %s;; esac\n" % (self.clip, self.clip))
        for f in self.bin.iterdir():
            f.chmod(0o755)
        self.state = self.tmp / "state"
        self.env = dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]), SP_BACKUP_STATE=str(self.state),
                        SP_REPO=str(REPO), SP_CLIPBOARD_OK="1", SP_KUBECONFIG=str(self.tmp / "kc"))

    def run_wrapper(self, *argv, stdin="\n"):
        import subprocess
        res = subprocess.run(["bash", self.WRAP, *argv], capture_output=True, text=True, input=stdin, env=self.env)
        return res.returncode, res.stdout, res.stderr

    def test_an_exported_staging_directory_is_never_deleted_by_any_trap(self):
        """Finding: cleanup_run did `rm -rf "$STAGING"` and honored a STAGING exported from the environment."""
        sentinel = self.tmp / "sentinel"
        sentinel.mkdir()
        (sentinel / "precious").write_text("x")
        self.env["STAGING"] = str(sentinel)
        self.env["STAGING_MADE"] = str(sentinel)  # nor can the ownership marker be forged from outside
        for argv in (("baseline",), ("keycheck",), ("keygen",), ("clock-start",), ("finalize",)):
            self.run_wrapper(*argv)
            self.assertTrue((sentinel / "precious").exists(), argv)
        text = (REPO / "scripts/specpulse-backup.sh").read_text()
        self.assertLess(text.index('STAGING=""; STAGING_MADE=""'), text.index("trap cleanup_run EXIT"))
        self.assertNotIn('rm -rf "$STAGING"; release', text)

    def test_a_successful_keygen_exits_zero_and_clears_the_clipboard(self):
        rc, out, err = self.run_wrapper("keygen")
        self.assertEqual(rc, 0, err)  # keygen never sets STATE: its cleanup must not touch a lock it never took
        self.assertNotIn("unbound variable", err)
        self.assertEqual(self.clip.read_text(), "")
        self.assertIn("Commit the public recipient", err)
        rc, out, err = self.run_wrapper("build")
        self.assertNotIn("unbound variable", err)

    def test_a_lock_is_released_only_by_the_invocation_that_took_it(self):
        import subprocess
        script = ("set -euo pipefail; export SP_BACKUP_SOURCE_ONLY=1 SP_REPO=%s; . %s; STATE=%s\n"
                  "mkdir -p \"$STATE/run.lock\"; echo other > \"$STATE/run.lock/owner\"\n"
                  "release_run_lock; test -d \"$STATE/run.lock\" && echo STILL-THERE\n"
                  "acquire_run_lock || echo REFUSED\n" % (REPO, self.WRAP, self.state))
        self.state.mkdir(mode=0o700)
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=self.env)
        self.assertIn("STILL-THERE", res.stdout)  # a lock this invocation never took is not removed
        self.assertIn("REFUSED", res.stdout)

    def test_every_cycle_mutation_is_refused_while_a_capture_owns_the_lock(self):
        import subprocess
        self.state.mkdir(mode=0o700)
        sleeper = subprocess.Popen(["sleep", "60"])
        self.addCleanup(sleeper.kill)
        start = subprocess.run(["bash", "-c", "export SP_BACKUP_SOURCE_ONLY=1 SP_REPO=%s; . %s; sp_proc_start %d" % (REPO, self.WRAP, sleeper.pid)],
                               capture_output=True, text=True, env=self.env).stdout.strip()
        lock = self.state / "run.lock"
        lock.mkdir(mode=0o700)  # a capture in its PREFLIGHT: copy.json and the copy pod do not exist yet
        (lock / "owner").write_text("%d %s" % (sleeper.pid, start))
        (lock / "containers").write_text("sp-dec-CAP\nsp-dc-CAP\n")
        sha = "a" * 40
        for argv in (("baseline",), ("baseline", "--supersede"), ("clock-start",), ("stopped", sha, sha, sha), ("finalize",)):
            before = self.log.read_text() if self.log.exists() else ""
            rc, out, err = self.run_wrapper(*argv)
            self.assertNotEqual(rc, 0, argv)
            self.assertIn("run-in-progress", err, argv)
            self.assertEqual(self.log.read_text() if self.log.exists() else "", before, argv)  # no tooling ran at all
            self.assertTrue(lock.is_dir() and (lock / "owner").exists(), argv)  # and the capture's lock is untouched
        # without an owner of the lock the same commands go through and release their own lock
        shutil.rmtree(lock)
        rc, out, err = self.run_wrapper("finalize")
        self.assertEqual(rc, 0, err)
        self.assertFalse(lock.exists())

    def test_recovery_waits_for_the_guard_that_serialises_acquire_release_and_recovery(self):
        import subprocess
        import time
        self.state.mkdir(mode=0o700)
        lock, guard = self.state / "run.lock", self.state / "run.guard"
        lock.mkdir(mode=0o700)
        (lock / "owner").write_text("999999 123")
        (lock / "containers").write_text("sp-dec-OLD\nsp-dc-OLD\n")
        sleeper = subprocess.Popen(["sleep", "60"])
        self.addCleanup(sleeper.kill)
        start = subprocess.run(["bash", "-c", "export SP_BACKUP_SOURCE_ONLY=1 SP_REPO=%s; . %s; sp_proc_start %d" % (REPO, self.WRAP, sleeper.pid)],
                               capture_output=True, text=True, env=self.env).stdout.strip()
        guard.mkdir(mode=0o700)  # another run is inside its acquire / recovery step
        (guard / "owner").write_text("%d %s" % (sleeper.pid, start))
        proc = subprocess.Popen(["bash", self.WRAP, "drill-down"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=self.env)
        time.sleep(1.5)
        self.assertIsNone(proc.poll())  # blocked on the guard, it has not looked at the lock
        self.assertTrue(lock.is_dir())
        self.assertEqual((lock / "owner").read_text(), "999999 123")
        shutil.rmtree(guard)
        out, err = proc.communicate("\n", timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("recovered the stale lock", err)
        # a guard left by a DEAD process is recognised as stale and does not wedge the next run
        guard.mkdir(mode=0o700)
        (guard / "owner").write_text("999998 1")
        rc, out, err = self.run_wrapper("finalize")
        self.assertEqual(rc, 0, err)

    def test_the_drill_memory_ceiling_is_validated_and_forwarded_to_the_tooling_container(self):
        """Finding: SP_DRILL_MEM_CEILING_MIB never reached the container (docker does not inherit host env): silently ignored."""
        self.env["SP_DRILL_MEM_CEILING_MIB"] = "4096"
        rc, out, err = self.run_wrapper("check")
        self.assertEqual(rc, 0, err)
        tooling = [ln for ln in self.log.read_text().splitlines() if "specpulse_backup.cli check" in ln]
        self.assertEqual(len(tooling), 1)
        self.assertIn("-e SP_DRILL_MEM_CEILING_MIB=4096 ", tooling[0])
        # unset: nothing forwarded (the library default applies)
        del self.env["SP_DRILL_MEM_CEILING_MIB"]
        self.log.write_text("")
        self.assertEqual(self.run_wrapper("check")[0], 0)
        self.assertNotIn("SP_DRILL_MEM_CEILING_MIB", self.log.read_text())
        # anything but a positive integer is refused before docker runs
        for bad in ("", "0", "-5", "abc", "1e3", "4096; id", "08x"):
            self.env["SP_DRILL_MEM_CEILING_MIB"] = bad
            self.log.write_text("")
            rc, out, err = self.run_wrapper("check")
            self.assertNotEqual(rc, 0, bad)
            self.assertIn("FAIL drill-mem-ceiling-invalid", err, bad)
            self.assertNotIn("specpulse_backup.cli", self.log.read_text(), bad)

    def test_an_ordinary_exit_keeps_the_lock_unless_the_tooling_container_is_proven_gone(self):
        """Finding: the EXIT trap released run.lock without inspecting $TOOL, so a capture that outlived a dropped or killed
        `docker run` client lost the only record of its container."""
        alive = self.tmp / "alive"
        alive.mkdir()
        (self.bin / "docker").write_text(
            "#!/bin/sh\nn=\"\"\nfor a in \"$@\"; do [ \"$p\" = --name ] && n=\"$a\"; p=\"$a\"; done\n"
            "case \"$1\" in\n"
            " rm) [ -e %(alive)s/daemon-down ] && exit 1; [ -e %(alive)s/stubborn ] || rm -f \"%(alive)s/$3\";;\n"
            # docker 29 answers "error: no such object: x"; older versions "Error: No such object: x" (marker old-wording)
            " inspect) [ -e %(alive)s/daemon-down ] && { echo 'error during connect: permission denied' >&2; exit 1; }; [ -e \"%(alive)s/$4\" ] && echo running || { if [ -e %(alive)s/old-wording ]; then echo 'Error: No such object: '$4 >&2; else echo 'error: no such object: '$4 >&2; fi; exit 1; };;\n"
            " run) case \"$*\" in *specpulse_backup.cli*) [ -e %(alive)s/client-dies ] && { : > \"%(alive)s/$n\"; exit 1; };; esac; echo 'PASS clock-started';;\n"
            "esac\nexit 0\n" % {"alive": alive})
        (self.bin / "docker").chmod(0o755)
        lock = self.state / "run.lock"
        # the client dies, the container is still running and cannot be removed: the lock and its record are KEPT
        (alive / "client-dies").write_text("")
        (alive / "stubborn").write_text("")
        rc, out, err = self.run_wrapper("clock-start")
        self.assertNotEqual(rc, 0)
        self.assertIn("FAIL recorded-container-still-running:sp-tool-", err)
        self.assertIn("run lock and its container record are KEPT", err)
        self.assertTrue(lock.is_dir())
        self.assertIn("sp-tool-", (lock / "containers").read_text())
        # the daemon is unreachable on top: the state is unknown, still kept
        shutil.rmtree(lock)
        for f in alive.iterdir():
            f.unlink()
        (alive / "client-dies").write_text("")
        (alive / "daemon-down").write_text("")
        rc, out, err = self.run_wrapper("clock-start")
        self.assertIn("FAIL recorded-container-state-unknown:sp-tool-", err)
        self.assertTrue(lock.is_dir())
        self.assertIn("sp-tool-", (lock / "containers").read_text())
        # the normal path: the container is gone (docker's own No such object answer, in either docker version's
        # wording), the lock is released
        shutil.rmtree(lock)
        for wording in ("docker 29", "older docker"):
            for f in alive.iterdir():
                f.unlink()
            if wording == "older docker":
                (alive / "old-wording").write_text("")
            rc, out, err = self.run_wrapper("clock-start")
            self.assertEqual(rc, 0, wording + ": " + err)
            self.assertFalse(lock.exists(), wording)
            # a killed client whose container is removable: removed, proven absent, released
            (alive / "client-dies").write_text("")
            rc, out, err = self.run_wrapper("clock-start")
            self.assertNotEqual(rc, 0, wording)
            self.assertNotIn("FAIL recorded-container-state-unknown", err, wording)
            self.assertFalse(lock.exists(), wording)

    def test_recovery_proves_the_killed_runs_tooling_container_is_gone_before_any_state_mutation(self):
        """Finding: the capture ran in an unnamed container that could outlive its killed wrapper while recovery cleared its
        records. The tooling container is named per run, recorded in the lock, and must be absent or exited before recovery."""
        alive = self.tmp / "alive"
        alive.mkdir()
        (self.bin / "docker").write_text(
            "#!/bin/sh\necho \"$@\" >> %(log)s\nn=\"$2\"\ncase \"$1\" in\n"
            " rm) [ -e %(alive)s/daemon-down ] && exit 1; [ -e %(alive)s/stubborn ] || rm -f \"%(alive)s/$3\";;\n"
            " inspect) [ -e %(alive)s/daemon-down ] && { echo 'error during connect: permission denied' >&2; exit 1; }; [ -e \"%(alive)s/$4\" ] && echo running || { echo 'Error: No such object: '$4 >&2; exit 1; };;\n"
            " run) echo 'PASS drill-down'; echo 'PASS no-pv-left';;\nesac\nexit 0\n" % {"log": self.log, "alive": alive})
        (self.bin / "docker").chmod(0o755)
        self.state.mkdir(mode=0o700)
        lock = self.state / "run.lock"

        def dead_run():
            shutil.rmtree(lock, ignore_errors=True)
            lock.mkdir(mode=0o700)
            (lock / "owner").write_text("999999 123")
            (lock / "containers").write_text("sp-dec-OLD\nsp-dc-OLD\nsp-tool-OLD\n")
        # a capture still running in the dead wrapper's tooling container: recovery removes it, proves it gone, then proceeds
        dead_run()
        (alive / "sp-tool-OLD").write_text("")
        rc, out, err = self.run_wrapper("drill-down")
        self.assertEqual(rc, 0, err)
        self.assertFalse((alive / "sp-tool-OLD").exists())
        # one that cannot be stopped: recovery refuses and the dead run's lock and records are left exactly as they were
        dead_run()
        (alive / "sp-tool-OLD").write_text("")
        (alive / "stubborn").write_text("")
        rc, out, err = self.run_wrapper("drill-down")
        self.assertNotEqual(rc, 0)
        self.assertIn("FAIL recorded-container-still-running:sp-tool-OLD", err)
        self.assertEqual((lock / "owner").read_text(), "999999 123")
        # the docker daemon is unreachable: removal AND inspection both fail while the capture may still be running. That is
        # NOT proof of absence: refuse, and leave the lock byte for byte as it was.
        (alive / "stubborn").unlink()
        (alive / "daemon-down").write_text("")
        before = {p.name: p.read_bytes() for p in lock.iterdir()}
        rc, out, err = self.run_wrapper("drill-down")
        self.assertNotEqual(rc, 0)
        self.assertIn("FAIL recorded-container-state-unknown:", err)
        self.assertEqual({p.name: p.read_bytes() for p in lock.iterdir()}, before)
        self.assertEqual([p.name for p in self.state.iterdir() if p.name.startswith("run.lock.stale")], [])
        # ... while the real "No such object" answer (the container is gone) still recovers
        (alive / "daemon-down").unlink()
        dead_run()
        rc, out, err = self.run_wrapper("drill-down")
        self.assertEqual(rc, 0, err)
        # the wrapper names its tooling container and records it in the lock
        text = (REPO / "scripts/specpulse-backup.sh").read_text()
        self.assertIn('docker run -i --name "$TOOL"', text)
        self.assertIn('"$DEC" "$DC" "$TOOL" > "$STATE/run.lock/containers"', text)

    def test_two_simultaneous_recoveries_of_one_dead_owner_never_touch_each_others_live_lock(self):
        import subprocess
        self.state.mkdir(mode=0o700)
        lock = self.state / "run.lock"
        for trial in range(12):
            shutil.rmtree(lock, ignore_errors=True)
            self.log.write_text("")
            lock.mkdir(mode=0o700)
            (lock / "owner").write_text("999999 123")  # no such process
            (lock / "containers").write_text("sp-dec-OLD\nsp-dc-OLD\n")
            procs = {}
            for tag in ("A", "B"):
                procs[tag] = subprocess.Popen(["bash", self.WRAP, "drill-down"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, text=True, env=dict(self.env, SP_TEST_TAG=tag))
            outs = {t: p.communicate("\n") for t, p in procs.items()}
            lines = self.log.read_text().splitlines()
            for tag, other in (("A", "B"), ("B", "A")):
                other_pid = procs[other].pid
                for ln in lines:
                    if ln.startswith(tag + ":"):
                        # a run removes containers named for ITSELF or the dead owner's recorded ones, never the other run's
                        self.assertNotIn("-%d-" % other_pid, ln, (trial, tag, ln))
            old_removals = [ln for ln in lines if "rm -f sp-dec-OLD" in ln]
            self.assertEqual(len(old_removals), 1, (trial, lines))  # the stale owner's containers go exactly once
            codes = sorted(p.returncode for p in procs.values())
            self.assertIn(0, codes, (trial, outs))  # at least one recovered and tore down
            self.assertFalse(lock.exists())
            self.assertFalse((self.state / "run.guard").exists())

    def test_recover_capture_command_recovers_the_dead_run_lock_first(self):
        self.state.mkdir(mode=0o700)
        lock = self.state / "run.lock"
        lock.mkdir(mode=0o700)
        (lock / "owner").write_text("999999 123")
        (lock / "containers").write_text("sp-dec-KILLED\nsp-dc-KILLED\n")
        rc, out, err = self.run_wrapper("recover-capture")
        self.assertEqual(rc, 0, err)
        calls = self.log.read_text()
        self.assertIn("rm -f sp-dec-KILLED", calls)
        self.assertIn("recover-capture", calls)  # the tooling step ran, under the fresh lock
        self.assertFalse(lock.exists())

    def test_drill_down_refuses_a_live_owner_and_recovers_only_a_dead_ones_lock(self):
        import subprocess
        self.state.mkdir(mode=0o700)
        lock = self.state / "run.lock"
        sleeper = subprocess.Popen(["sleep", "60"])
        self.addCleanup(sleeper.kill)

        def owner(pid):
            res = subprocess.run(["bash", "-c", "export SP_BACKUP_SOURCE_ONLY=1 SP_REPO=%s; . %s; sp_proc_start %d" % (REPO, self.WRAP, pid)],
                                 capture_output=True, text=True, env=self.env)
            return "%d %s" % (pid, res.stdout.strip())

        lock.mkdir(mode=0o700)
        (lock / "containers").write_text("sp-dec-LIVE\nsp-dc-LIVE\n")
        (lock / "owner").write_text(owner(sleeper.pid))
        rc, out, err = self.run_wrapper("drill-down")
        self.assertNotEqual(rc, 0)
        self.assertIn("run-in-progress", err)
        self.assertTrue(lock.is_dir())  # the live run's lock survives
        calls = self.log.read_text() if self.log.exists() else ""
        self.assertNotIn("sp-dec-LIVE", calls)  # none of the live run's containers was touched
        self.assertNotIn("drill-down", calls)  # and no teardown was started
        # the same PID but a DIFFERENT start identity is a recycled PID: the owner is dead, the lock is stale
        (lock / "owner").write_text("%d Thu Jan  1 00:00:00 1970" % sleeper.pid)
        (lock / "containers").write_text("sp-dec-OLD\nsp-dc-OLD\nsomething-else\n")
        rc, out, err = self.run_wrapper("drill-down")
        self.assertEqual(rc, 0, err)
        calls = self.log.read_text()
        self.assertIn("rm -f sp-dec-OLD", calls)
        self.assertIn("rm -f sp-dc-OLD", calls)
        self.assertNotIn("something-else", calls)  # only recorded, correctly named containers
        self.assertFalse(lock.exists())
        # a lock with no readable owner is NOT assumed stale
        lock.mkdir(mode=0o700)
        rc, out, err = self.run_wrapper("drill-down")
        self.assertNotEqual(rc, 0)
        self.assertTrue(lock.is_dir())


class ContainerHygieneTests(unittest.TestCase):
    """The recipes that see plaintext or the key run with no logging, memory-backed scratch and no core dumps."""

    def test_wrapper_flags(self):
        text = (REPO / "scripts/specpulse-backup.sh").read_text()
        for role in ("run_keygen()", "start_decryptor()", "run_tooling()", "start_dataclient()"):
            self.assertIn(role, text)
        self.assertEqual(text.count("--log-driver=none"), 1)  # one shared flag set, used by every role
        self.assertIn("--ulimit core=0", text)
        self.assertIn("--tmpfs", text)
        self.assertIn("10.251.", text)
        for role in ("run_keygen", "start_decryptor"):
            body = text.split(role + "()")[1].split("\n}\n")[0]
            self.assertIn("--network none", body, role)
        dec = text.split("start_decryptor()")[1].split("\n}\n")[0]
        self.assertNotIn("kubeconfig", dec)
        self.assertNotIn("$PWD", dec)
        self.assertEqual(dec.count("clip_take"), 1)  # ingested ONCE, cleared and verified empty inside clip_take
        self.assertNotIn("clip_get", dec)
        self.assertNotIn("10001:10001\n", text.split("HYGIENE=(")[1].split(")")[0])  # no fixed user in the shared flags
        self.assertNotIn("RCLONE_NO_CHECK_CERTIFICATE", text)  # TLS is verified against the versitygw CA
        self.assertNotIn("< <(", text)  # process substitution hides the producer's exit status
        self.assertNotIn("<<<\"$creds", text)  # no credential in a here-string
        self.assertNotIn("RCLONE_CONFIG_SPUP_ACCESS", text)  # credentials are not environment variables

    def test_just_recipes_quote_every_argument(self):
        text = (REPO / "justfile").read_text()
        for line in text.splitlines():
            if "scripts/specpulse-backup.sh" in line and "{{" in line:
                for expr in re.findall(r"\{\{(.*?)\}\}", line):
                    self.assertTrue(expr.startswith("quote("), line)
        self.assertNotIn("{{args}}", text.split("sp-backup-build")[1])


@unittest.skipUnless(have("bash"), "bash is needed for the wrapper library tests")
class WrapperLibraryTests(unittest.TestCase):
    LIB = str(REPO / "scripts/specpulse-backup-lib.sh")

    def sh(self, script, env=None):
        import subprocess
        return subprocess.run(["bash", "-c", ". %s; %s" % (self.LIB, script)], capture_output=True, text=True,
                              env=dict(os.environ, **(env or {})))

    def test_validators_refuse_everything_but_the_exact_shape(self):
        ok = {"sp_valid_stamp": "20261214T101500Z", "sp_valid_sha256": "a" * 64, "sp_valid_commit": "b" * 40,
              "sp_valid_recipient": PUB}
        for fn, value in ok.items():
            self.assertEqual(self.sh("%s '%s'" % (fn, value)).returncode, 0, fn)
            for bad in ("", "x; rm -rf /", value + "x", value[:-1], "$(id)", value.upper() if fn != "sp_valid_stamp" else "20261214t101500z"):
                self.assertNotEqual(self.sh("%s %s" % (fn, shlex_quote(bad))).returncode, 0, (fn, bad))

    def test_job_name_is_lowercase_rfc1123(self):
        out = self.sh("sp_job_name 20261214T101500Z").stdout.strip()
        self.assertEqual(out, "rclone-specpulse-20261214t101500z")
        self.assertRegex(out, r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
        self.assertLessEqual(len(out), 63)
        self.assertNotEqual(self.sh("sp_job_name 'bad stamp'").returncode, 0)

    def test_state_dir_is_provisioned_owner_only_and_never_inside_a_repository(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25state-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        state = tmp / "state"
        res = self.sh("sp_provision_state %s" % shlex_quote(str(state)))
        self.assertEqual(res.returncode, 0, res.stderr)
        for sub in ("sets", "readback", "run"):
            self.assertEqual(oct((state / sub).stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(state.stat().st_mode & 0o777), "0o700")
        state.chmod(0o755)  # a wrong mode is repaired, not trusted
        self.assertEqual(self.sh("sp_provision_state %s" % shlex_quote(str(state))).returncode, 0)
        self.assertEqual(oct(state.stat().st_mode & 0o777), "0o700")
        if have("git"):
            import subprocess
            subprocess.run(["git", "init", "-q", str(tmp / "repo")], check=True)
            res = self.sh("sp_provision_state %s" % shlex_quote(str(tmp / "repo" / "state")))
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("state-inside-a-repository", res.stderr)
        # not creatable: a file in the way
        (tmp / "file").write_text("x")
        self.assertNotEqual(self.sh("sp_provision_state %s" % shlex_quote(str(tmp / "file" / "d"))).returncode, 0)

    # ---- Windows hosts (Git Bash): the emulated mode is never proof; only the ACL proof (a PowerShell run) is. The proof itself
    # needs real NTFS and is exercised by scripts/tests/specpulse-backup-acl-live.sh; here PATH stubs play Git Bash's uname and
    # cygpath, a powershell.exe whose answer each case sets, and chmod, stat and mkdir that log every call: chmod does nothing
    # (as on Git Bash's noacl mount) and stat reports mode 700 (a fake mode that must not be believed).
    def _stubbed(self, names):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25win-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        b = tmp / "bin"
        b.mkdir()
        log = tmp / "calls"
        log.write_text("")
        bodies = {
            "uname": '[ -n "${STUB_UNAME_FAIL:-}" ] && exit 1; printf "%s\\n" "${STUB_UNAME-MINGW64_NT-10.0-26100}"',
            "cygpath": 'echo "cygpath $*" >> LOG; [ -n "${STUB_CYGPATH_FAIL:-}" ] && exit 1\n'
                       'p="${!#}"; case "$1" in -au) printf "%s\\n" "$p" ;; -aw) printf "W:%s\\n" "$p" ;; *) exit 2 ;; esac',
            "powershell.exe": 'echo "powershell SP_ACL_PATH=$SP_ACL_PATH SP_ACL_SUBDIRS=$SP_ACL_SUBDIRS" >> LOG\n'
                              'if [ -n "${STUB_PS_CREATE:-}" ]; then d="${SP_ACL_PATH#W:}"; MKDIR -p "$d"\n'
                              '  for s in $SP_ACL_SUBDIRS; do MKDIR -p "$d/$s"; done; fi\n'
                              'printf "%b" "${STUB_PS_OUT-PASS\\r\\n}"; exit "${STUB_PS_RC:-0}"',
            "chmod": 'echo "chmod $*" >> LOG; exit 0',
            "stat": 'echo "stat $*" >> LOG\n'
                    'case "$*" in "-f -c %T "*) [ -n "${STUB_FSTYPE_FAIL:-}" ] && exit 1\n'
                    '  [ -n "${STUB_FSTYPE_AT:-}" ] && [ "${!#}" = "$STUB_FSTYPE_AT" ] && { echo v9fs; exit 0; }\n'
                    '  printf "%s\\n" "$STUB_FSTYPE" ;;\n'
                    '  "-c %a "*) [ -n "${STUB_MODE:-}" ] && { printf "%s\\n" "$STUB_MODE"; exit 0; }; exec STAT "$@" ;;\n'
                    '  *) exec STAT "$@" ;; esac',
            "mkdir": 'echo "mkdir $*" >> LOG; exec MKDIR "$@"',
        }
        for name in names:
            body = bodies[name].replace("LOG", shlex_quote(str(log))).replace("MKDIR", shutil.which("mkdir"))
            (b / name).write_text("#!/bin/bash\n" + body.replace("STAT", shutil.which("stat")) + "\n")
            (b / name).chmod(0o755)
        return tmp

    def _provision(self, tmp, state=None, path_tail=None, **env):
        state = state or tmp / "state"
        e = {"PATH": "%s:%s" % (tmp / "bin", path_tail or os.environ["PATH"]), "STUB_PS_CREATE": "1", "STUB_MODE": "700"}
        e.update(env)
        res = self.sh("sp_provision_state %s" % shlex_quote(str(state)), e)
        calls = (tmp / "calls").read_text().splitlines()
        return res, calls, state

    WIN = ("uname", "cygpath", "powershell.exe", "chmod", "stat", "mkdir")

    def assertNoModeTools(self, calls):
        self.assertEqual([c for c in calls if c.split()[0] in ("chmod", "stat", "mkdir")], [], "a mode tool ran on Windows")

    def test_windows_state_is_accepted_only_when_the_acl_proof_passes(self):
        for out in ("PASS\r\n", "PASS\n"):
            tmp = self._stubbed(self.WIN)
            res, calls, state = self._provision(tmp, STUB_PS_OUT=out)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout, os.path.realpath(state))
            self.assertEqual([c for c in calls if c.startswith("powershell")],
                             ["powershell SP_ACL_PATH=W:%s SP_ACL_SUBDIRS=sets readback run" % state])
            self.assertEqual([c for c in calls if c.startswith("cygpath")], ["cygpath -au %s" % state, "cygpath -aw %s" % state])
            self.assertNoModeTools(calls)

    def test_windows_fake_mode_700_is_refused_unless_the_acl_proof_passes(self):
        cases = [  # (stdout, exit status, the refusal)
            ("state-acl-inherits\r\n", 1, "state-acl-inherits"),
            ("state-acl-other-principal\r\n", 1, "state-acl-other-principal"),
            ("state-acl-not-the-owner-only-rule\r\n", 1, "state-acl-not-the-owner-only-rule"),
            ("state-acl-descendant-other-principal\r\n", 1, "state-acl-descendant-other-principal"),
            ("state-acl-reparse-point\r\n", 1, "state-acl-reparse-point"),
            ("state-acl-unsupported-entry\r\n", 1, "state-acl-unsupported-entry"),
            ("state-acl-descendant-unsupported-entry\r\n", 1, "state-acl-descendant-unsupported-entry"),
            ("state-acl-null-dacl\r\n", 1, "state-acl-null-dacl"),
            ("state-acl-path-not-canonical\r\n", 1, "state-acl-path-not-canonical"),
            ("state-acl-descendant-ambiguous-name\r\n", 1, "state-acl-descendant-ambiguous-name"),
            ("state-acl-inherits\r\n", 0, "state-acl-inherits"),     # a token is a refusal whatever the exit status
            ("PASS\r\n", 1, "state-acl-unverifiable"),                # PASS with a failed exit is not a pass
            ("PA\rSS\r\n", 0, "state-acl-unverifiable"),              # exactly PASS and one line end, nothing else
            ("PASS\r\r\n", 0, "state-acl-unverifiable"),
            ("PASS\r\n\n", 0, "state-acl-unverifiable"),              # a trailing blank line is not lost and not accepted
            ("PASS\r\n\r\n", 0, "state-acl-unverifiable"),
            ("\nPASS\r\n", 0, "state-acl-unverifiable"),
            ("PASS", 0, "state-acl-unverifiable"),
            ("PASS\r\nPASS\r\n", 0, "state-acl-unverifiable"),
            ("WARNING: x\r\nPASS\r\n", 0, "state-acl-unverifiable"),
            ("OK\r\n", 0, "state-acl-unverifiable"),
            ("", 0, "state-acl-unverifiable"),
            ("FAIL state-acl-x; rm -rf /\r\n", 1, "state-acl-unverifiable"),
            # an unmodeled exception: its .NET type name is reported (no message); nothing else may ride along
            ("state-acl-error (System.UnauthorizedAccessException)\r\n", 1,
             "state-acl-error (System.UnauthorizedAccessException)"),
            ("state-acl-error (System.Management.Automation.RuntimeException)\r\n", 1,
             "state-acl-error (System.Management.Automation.RuntimeException)"),
            ("state-acl-error (a b)\r\n", 1, "state-acl-unverifiable"),
            ("state-acl-error (x); rm -rf /\r\n", 1, "state-acl-unverifiable"),
            ("state-acl-error ()\r\n", 1, "state-acl-unverifiable"),
            ("state-acl-inherits (System.X)\r\n", 1, "state-acl-unverifiable"),
        ]
        for out, rc, want in cases:
            tmp = self._stubbed(self.WIN)
            res, calls, state = self._provision(tmp, STUB_PS_OUT=out, STUB_PS_RC=str(rc))
            self.assertNotEqual(res.returncode, 0, (out, rc))
            self.assertIn("FAIL " + want, res.stderr, (out, rc))
            self.assertEqual(res.stdout, "", (out, rc))
            self.assertNoModeTools(calls)

    def test_windows_without_powershell_cygpath_or_a_host_answer_refuses(self):
        tmp = self._stubbed([n for n in self.WIN if n != "powershell.exe"])
        res, calls, _ = self._provision(tmp, path_tail="/usr/bin:/bin")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("FAIL state-acl-unverifiable", res.stderr)
        self.assertNoModeTools(calls)
        tmp = self._stubbed(self.WIN)
        res, calls, _ = self._provision(tmp, STUB_CYGPATH_FAIL="1")
        self.assertIn("FAIL state-acl-path", res.stderr)
        self.assertEqual([c for c in calls if c.startswith("powershell")], [])
        # never a fall-through to mode checks: no answer, or a host that is neither Git Bash/MSYS2/Cygwin nor Linux (the fake
        # 700 from the stat stub must not be read)
        for env in ({"STUB_UNAME_FAIL": "1"}, {"STUB_UNAME": ""}, {"STUB_UNAME": "Windows_NT"}, {"STUB_UNAME": "Darwin"},
                    {"STUB_UNAME": "FreeBSD"}, {"STUB_UNAME": "linux"}):
            tmp = self._stubbed(self.WIN)
            res, calls, state = self._provision(tmp, **env)
            self.assertNotEqual(res.returncode, 0, env)
            self.assertIn("FAIL state-host-unknown", res.stderr, env)
            self.assertEqual(calls, [], env)
            self.assertFalse(state.exists(), env)

    def test_windows_a_dot_component_refuses_before_any_conversion(self):
        # and a name ending in a dot or a space, which Win32 would read as another object
        for path in ("{t}/x/../state", "{t}/./state", "{t}\\x\\..\\state", "C:\\Users\\u\\.\\state", "{t}/state/..",
                     "{t}/state.", "{t}/x./state", "{t}/state ", "{t}/x /state", "C:\\Users\\u\\state.", "{t}\\x \\state"):
            tmp = self._stubbed(self.WIN)
            res, calls, _ = self._provision(tmp, state=path.format(t=tmp))
            self.assertNotEqual(res.returncode, 0, path)
            self.assertIn("FAIL state-acl-path", res.stderr, path)
            self.assertEqual(calls, [], path)  # not even cygpath ran
        # characters Git Bash maps to others on NTFS, and control characters: refused before PowerShell
        for name in ("a:b", "a*b", "a?b", 'a"b', "a<b", "a>b", "a|b", "a\tb"):
            tmp = self._stubbed(self.WIN)
            res, calls, _ = self._provision(tmp, state=tmp / name)
            self.assertIn("FAIL state-acl-path", res.stderr, name)
            self.assertEqual([c for c in calls if c.startswith("powershell")], [], name)
        tmp = self._stubbed(self.WIN)
        res, _, _ = self._provision(tmp, state=tmp / ".sp-backup")  # a leading dot in a NAME is fine
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_windows_a_link_on_the_path_refuses_before_the_proof(self):
        tmp = self._stubbed(self.WIN)
        (tmp / "real").mkdir()
        (tmp / "link").symlink_to(tmp / "real")
        for state in (tmp / "link", tmp / "link" / "state"):
            res, calls, _ = self._provision(tmp, state=state)
            self.assertNotEqual(res.returncode, 0, state)
            self.assertIn("FAIL state-acl-reparse-point", res.stderr, state)
            self.assertEqual([c for c in calls if c.startswith("powershell")], [], state)
        self.assertEqual(list((tmp / "real").iterdir()), [])

    def test_owner_only_dir_takes_only_plain_subdirectory_names(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25sub-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        for bad in ("a b", "../x", "x/y", "", "A"):
            res = self.sh("sp_owner_only_dir %s %s" % (shlex_quote(str(tmp / "d")), shlex_quote(bad)))
            self.assertIn("FAIL state-bad-subdirectory", res.stderr, bad)
            self.assertFalse((tmp / "d").exists(), bad)
        res = self.sh("sp_owner_only_dir %s" % shlex_quote(str(tmp / "d")))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(oct((tmp / "d").stat().st_mode & 0o777), "0o700")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the filesystem-type check is Linux-only")
    def test_linux_state_on_a_filesystem_that_does_not_enforce_modes_is_refused_even_at_700(self):
        for fstype in ("v9fs", "9p", "fuseblk", "fakeowner", "virtiofs", "vfat", "cifs", "UNKNOWN (0x794c7630)", ""):
            tmp = self._stubbed(["stat"])
            res, _, state = self._provision(tmp, STUB_FSTYPE=fstype, STUB_MODE="")
            self.assertNotEqual(res.returncode, 0, fstype)
            self.assertIn("FAIL state-mode-not-enforced-filesystem", res.stderr, fstype)
            self.assertEqual(oct(state.stat().st_mode & 0o777), "0o700", fstype)  # the real mode was 700: still refused
        tmp = self._stubbed(["stat"])
        res, _, _ = self._provision(tmp, STUB_FSTYPE_FAIL="1", STUB_MODE="")
        self.assertIn("FAIL state-mode-not-enforced-filesystem", res.stderr)
        for fstype in ("ext2/ext3", "xfs", "btrfs", "tmpfs", "overlayfs"):
            tmp = self._stubbed(["stat"])
            res, _, _ = self._provision(tmp, STUB_FSTYPE=fstype, STUB_MODE="")
            self.assertEqual(res.returncode, 0, (fstype, res.stderr))

    @unittest.skipUnless(sys.platform.startswith("linux"), "the per-directory checks are Linux-only")
    def test_linux_each_subdirectory_is_checked_on_its_own(self):
        # a subdirectory on a separate mount that does not enforce modes
        tmp = self._stubbed(["stat"])
        state = tmp / "state"
        res, _, _ = self._provision(tmp, STUB_FSTYPE="ext4", STUB_FSTYPE_AT=str(state / "readback"), STUB_MODE="")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("FAIL state-mode-not-enforced-filesystem", res.stderr)
        # a symlinked top or subdirectory: refused, and nothing is created or chmodded through it
        for link_at in ("state", "state/sets"):
            tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25link-"))
            self.addCleanup(shutil.rmtree, tmp, True)
            elsewhere = tmp / "elsewhere"
            elsewhere.mkdir(mode=0o755)
            elsewhere.chmod(0o755)
            if link_at != "state":
                (tmp / "state").mkdir(mode=0o700)
            (tmp / link_at).symlink_to(elsewhere)
            res = self.sh("sp_provision_state %s" % shlex_quote(str(tmp / "state")))
            self.assertNotEqual(res.returncode, 0, link_at)
            self.assertIn("FAIL state-symlink", res.stderr, link_at)
            self.assertEqual(oct(elsewhere.stat().st_mode & 0o777), "0o755", link_at)
            self.assertEqual(list(elsewhere.iterdir()), [], link_at)
        # a symlinked top named with a trailing slash (`-L dir/` follows the link), a `..` or `.` component, the root
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25slash-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "elsewhere").mkdir(mode=0o755)
        (tmp / "elsewhere").chmod(0o755)
        (tmp / "state").symlink_to(tmp / "elsewhere")
        for given, want in (("%s/state/" % tmp, "state-symlink"), ("%s/state//" % tmp, "state-symlink"),
                            ("%s/x/../state" % tmp, "state-path"), ("%s/./state" % tmp, "state-path"), ("/", "state-path")):
            res = self.sh("sp_provision_state %s" % shlex_quote(given))
            self.assertNotEqual(res.returncode, 0, given)
            self.assertIn("FAIL " + want, res.stderr, given)
        self.assertEqual(oct((tmp / "elsewhere").stat().st_mode & 0o777), "0o755")
        self.assertEqual(list((tmp / "elsewhere").iterdir()), [])
        # a trailing slash on a real directory is fine, and the printed path is that directory
        res = self.sh("sp_provision_state %s" % shlex_quote("%s/real/" % tmp))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, os.path.realpath(tmp / "real"))
        # a subdirectory that is a file: refused
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25sub2-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "state").mkdir(mode=0o700)
        (tmp / "state" / "run").write_text("x")
        res = self.sh("sp_provision_state %s" % shlex_quote(str(tmp / "state")))
        self.assertIn("FAIL state-not-a-directory", res.stderr)
        # every subdirectory's mode is repaired one by one
        (tmp / "state" / "run").unlink()
        for sub in ("sets", "readback"):  # created by the refused run; a wrong mode on each
            (tmp / "state" / sub).chmod(0o755)
        res = self.sh("sp_provision_state %s" % shlex_quote(str(tmp / "state")))
        self.assertEqual(res.returncode, 0, res.stderr)
        for sub in ("sets", "readback", "run"):
            self.assertEqual(oct((tmp / "state" / sub).stat().st_mode & 0o777), "0o700", sub)

    @unittest.skipUnless(sys.platform.startswith("linux"), "the Linux checks of the read-back config")
    def test_the_readback_config_must_sit_owner_only_outside_the_state_and_nothing_is_repaired(self):
        tmp = pathlib.Path(os.path.realpath(tempfile.mkdtemp(prefix="sp25rbconf-")))
        self.addCleanup(shutil.rmtree, tmp, True)
        state = tmp / "state"
        state.mkdir(mode=0o700)
        rb = tmp / "rb"
        rb.mkdir(mode=0o700)
        conf = rb / "rclone.conf"
        conf.write_text("x")
        conf.chmod(0o600)

        def check(path, st=state):
            return self.sh("sp_readback_conf %s %s" % (shlex_quote(str(path)), shlex_quote(str(st))))
        res = check(conf)
        self.assertEqual((res.returncode, res.stdout), (0, str(conf)), res.stderr)
        conf.chmod(0o400)
        self.assertEqual(check(conf).returncode, 0)
        # a group- or world-readable file, a directory that is not 700 (and stays as it was), a link, a missing file
        conf.chmod(0o640)
        self.assertIn("FAIL readback-conf-not-owner-only", check(conf).stderr)
        conf.chmod(0o600)
        rb.chmod(0o750)
        self.assertIn("FAIL state-not-owner-only", check(conf).stderr)
        self.assertEqual(oct(rb.stat().st_mode & 0o777), "0o750")  # proved, never repaired
        rb.chmod(0o700)
        (rb / "link.conf").symlink_to(conf)
        self.assertIn("FAIL readback-conf-missing", check(rb / "link.conf").stderr)
        self.assertIn("FAIL readback-conf-missing", check(rb / "nope.conf").stderr)
        self.assertFalse((tmp / "absent").exists())
        self.assertIn("FAIL readback-conf-missing", check(tmp / "absent" / "rclone.conf").stderr)
        self.assertFalse((tmp / "absent").exists())  # nothing created
        # relative or Windows-form paths, and a config inside the state directory, by path or by an alias of it
        self.assertIn("FAIL readback-conf-path", check("rb/rclone.conf").stderr)
        self.assertIn("FAIL readback-conf-path", check("C:\\Users\\u\\rclone.conf").stderr)
        inside = state / "rclone.conf"
        inside.write_text("x")
        inside.chmod(0o600)
        self.assertIn("FAIL readback-dir-inside-the-state-directory", check(inside).stderr)
        (tmp / "alias").symlink_to(state)
        self.assertIn("FAIL readback-dir-inside-the-state-directory", check(inside, tmp / "alias").stderr)

    @unittest.skipUnless(have("git"), "git is not in the tooling image")
    def test_sops_records_come_from_the_applied_revisions_not_the_latest_change(self):
        import subprocess
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sp25sops-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        git = lambda *a: subprocess.run(["git", "-C", str(tmp), "-c", "user.email=a@b", "-c", "user.name=n", *a],  # noqa: E731
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        files = ["kubernetes/apps/specpulse-hosted/install/specpulse-hosted-keys.sops.yaml",
                 "kubernetes/apps/specpulse-hosted/identity/specpulse-hosted-install.sops.yaml",
                 "kubernetes/apps/specpulse-hosted/app/specpulse-hosted-google.sops.yaml"]
        for f in files:
            (tmp / f).parent.mkdir(parents=True, exist_ok=True)
            (tmp / f).write_text("v1 " + f)
        git("add", "-A")
        git("commit", "-qm", "applied")
        applied = git("rev-parse", "HEAD")
        for f in files:
            (tmp / f).write_text("v2 " + f)  # ALL THREE change after the applied revision
        git("commit", "-qam", "later")
        revs = "".join("%s main@sha1:%s\n" % (ks, applied) for ks in lib.FLUX_KUSTOMIZATIONS)
        res = self.sh("printf %%s %s | sp_sops_records %s" % (shlex_quote(revs), shlex_quote(str(tmp))))
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = [ln.split() for ln in res.stdout.splitlines()]
        self.assertEqual([r[0] for r in rows], ["keys", "install", "google"])
        for (name, commit, blob), f in zip(rows, files):
            self.assertEqual(commit, applied)
            body = self.sh("sp_sops_blob %s %s %s %s" % (shlex_quote(str(tmp)), commit, blob, f)).stdout
            self.assertEqual(body, "v1 " + f)  # the OLD content, though the file changed since
            self.assertNotEqual(self.sh("sp_sops_blob %s %s %s %s" % (shlex_quote(str(tmp)), commit, "0" * 40, f)).returncode, 0)


def shlex_quote(value):
    import shlex
    return shlex.quote(value)


if __name__ == "__main__":
    unittest.main()
