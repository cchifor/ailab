"""Pins the phase 2.5 offline backup and restore mechanics (scripts/specpulse_backup, plans/2026-12-14-specpulse-hosted-phase25-backup-plan.md).

Verifier tests run on synthetic SQLite volumes; orchestration tests run the pure decision functions on cluster-state
fixtures (a stub, never a cluster); policy tests pin the pod and drill templates. Throwaway data only.
"""
import copy
import io
import os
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
from specpulse_backup import capture, inventory, kube, lib, passthru, verify  # noqa: E402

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
    return {"dbs": {k: verify.describe_db(verify._db_path(roots, k)) for k in keys}}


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
        conn.execute("INSERT INTO members VALUES ('s','b',?,1,NULL,'ready',0)", (WS1,))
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
        base = {"dbs": {verify.IDENTITY: verify.describe_db(disp / "identity.db")}}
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
        base = {"dbs": {verify.IDENTITY: verify.describe_db(disp / "identity.db")}}
        self.assertEqual(base["dbs"][verify.IDENTITY]["counts"]["tickets"], 400)
        self.assertEqual(self.failed(self.run_verify(base)), [])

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
REVS = {ks: "main@sha1:%040d" % i for i, ks in enumerate(lib.FLUX_KUSTOMIZATIONS)}
BASE = {"installer_job": "install-r1"}


def good_snap():
    return {
        "context": "admin@ai",
        "deployments": {"specpulse-hosted": 0, "identity": 0},
        "flux": dict(REVS),
        "pods": [
            {"uid": "u-pg1", "name": "sp-identity-pg-1", "phase": "Running", "labels": {}, "claims": [], "job": None},
            {"uid": "u-pg2", "name": "sp-identity-pg-2", "phase": "Running", "labels": {}, "claims": [], "job": None},
            {"uid": "u-inst", "name": "install-r1-x", "phase": "Succeeded", "labels": {}, "claims": [], "job": "install-r1"},
        ],
        "attachments": [], "claims_pv": {"control": "pv-c", "customers": "pv-d"},
        "primary": {"current": "sp-identity-pg-1", "target": "sp-identity-pg-1", "uid": "u-pg1", "in_recovery": False},
        "sessions": 0, "installer_complete": True,
    }


def with_copy_pod(snap, node="n1"):
    snap = copy.deepcopy(snap)
    snap["pods"].append({"uid": "u-copy", "name": "sp-backup-copy", "phase": "Running", "node": node,
                         "labels": dict(lib.COPY_LABEL), "claims": ["control", "customers"], "job": None})
    snap["attachments"] = [{"pv": "pv-c", "node": node}, {"pv": "pv-d", "node": node}]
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

    def test_stop_commits_may_change_only_replicas(self):
        ok = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-  replicas: 1\n+  replicas: 0\n"
        self.assertTrue(lib.replicas_only(ok))
        self.assertFalse(lib.replicas_only(ok + "+  image: other\n"))
        self.assertFalse(lib.replicas_only(""))

    def test_good_snapshots_pass_before_and_during_the_copy(self):
        self.assertEqual(lib.check_quiesced(good_snap(), BASE, None, REVS), [])
        self.assertEqual(lib.check_quiesced(with_copy_pod(good_snap()), BASE, RUN, REVS), [])

    def test_completed_installer_of_a_later_revision_is_allowed_only_by_name(self):
        snap = good_snap()
        snap["pods"][2]["job"] = "install-r2"
        self.assertEqual(lib.check_quiesced(snap, BASE, None, REVS), ["unexpected-pod"])
        self.assertEqual(lib.check_quiesced(snap, {"installer_job": "install-r2"}, None, REVS), [])
        snap["installer_complete"] = False
        self.assertIn("unexpected-pod", lib.check_quiesced(snap, {"installer_job": "install-r2"}, None, REVS))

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
        self.assertIn("attachment-other-node", mutate(lambda s: s["attachments"].append({"pv": "pv-c", "node": "n2"}), run=RUN))
        self.assertIn("copy-pod-moved", mutate(lambda s: s["pods"][-1].update(node="n2"), run=RUN))
        self.assertIn("copy-pod-label", mutate(lambda s: s["pods"][-1]["labels"].clear(), run=RUN))

    def test_active_bootstrap_admin_pod_is_a_writer(self):
        snap = good_snap()
        snap["pods"].append({"uid": "u-kc", "name": "kc-bootstrap-admin", "phase": "Running",
                             "labels": {"app.kubernetes.io/name": "identity"}, "claims": [], "job": None})
        self.assertEqual(lib.check_quiesced(snap, BASE, None, REVS), ["unexpected-pod"])

    def test_terminating_or_same_node_writer_naming_a_claim_is_refused(self):
        snap = with_copy_pod(good_snap())
        snap["pods"].append({"uid": "u-w", "name": "specpulse-hosted-old", "phase": "Running", "node": "n1",
                             "terminating": True, "labels": {}, "claims": ["customers"], "job": None})
        codes = lib.check_quiesced(snap, BASE, RUN, REVS)
        self.assertIn("unexpected-pod", codes)
        self.assertIn("writer-names-claim", codes)

    def test_attachment_before_the_copy_pod_exists_is_refused(self):
        snap = good_snap()
        snap["attachments"] = [{"pv": "pv-c", "node": "n1"}]
        self.assertEqual(lib.check_quiesced(snap, BASE, None, REVS), ["attachment-before-copy-pod"])

    def test_a_writer_that_vanishes_before_the_final_sample_still_fails(self):
        events = [{"kind": "pod", "uid": "u-copy", "name": "sp-backup-copy"},
                  {"kind": "pod", "uid": "u-pg1", "name": "sp-identity-pg-1"},
                  {"kind": "pod", "uid": "u-ghost", "name": "specpulse-hosted-zzz"},
                  {"kind": "primary", "uid": "u-pg1"}]
        self.assertEqual(lib.evaluate_watch(events, {"u-copy"}, "u-pg1", True), ["transient-writer"])
        self.assertEqual(lib.evaluate_watch(events[:2] + events[3:], {"u-copy"}, "u-pg1", True), [])
        self.assertEqual(lib.evaluate_watch(events[:2], {"u-copy"}, "u-pg1", False), ["watch-gap"])
        self.assertEqual(lib.evaluate_watch([{"kind": "primary", "uid": "u-new"}], set(), "u-pg1", True),
                         ["primary-transition"])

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
            "context": "admin@ai",
            "deployments": {"items": [{"metadata": {"name": "identity"}, "spec": {"replicas": 0}},
                                      {"metadata": {"name": "specpulse-hosted"}, "spec": {"replicas": 0}}]},
            "pods": {"items": [{"metadata": {"uid": "u1", "name": "install-r2-abc", "labels": {},
                                             "ownerReferences": [{"kind": "Job", "name": "install-r2"}]},
                                "status": {"phase": "Succeeded"}, "spec": {"nodeName": "n1", "volumes": []}},
                               {"metadata": {"uid": "u2", "name": "sp-identity-pg-1", "deletionTimestamp": "t"},
                                "status": {"phase": "Running"},
                                "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": "sp-identity-pg-1"}}]}}]},
            "flux": {"items": [{"metadata": {"name": "specpulse-hosted-app"}, "status": {"lastAppliedRevision": "r"}}]},
            "pvcs": {"items": [{"metadata": {"name": "control"}, "spec": {"volumeName": "pv-c"}},
                               {"metadata": {"name": "customers"}, "spec": {"volumeName": "pv-d"}},
                               {"metadata": {"name": "other"}, "spec": {"volumeName": "pv-x"}}]},
            "attachments": {"items": [{"spec": {"source": {"persistentVolumeName": "pv-c"}, "nodeName": "n1"}},
                                      {"spec": {"source": {"persistentVolumeName": "pv-x"}, "nodeName": "n2"}}]},
            "cluster": {"status": {"currentPrimary": "sp-identity-pg-1", "targetPrimary": "sp-identity-pg-1"}},
            "primary_uid": "u2", "in_recovery": False, "sessions": 0,
            "installer_job": {"status": {"succeeded": 1}},
        }
        snap = kube.build_snapshot(raw)
        self.assertEqual(snap["claims_pv"], {"control": "pv-c", "customers": "pv-d"})
        self.assertEqual(snap["attachments"], [{"pv": "pv-c", "node": "n1"}])
        self.assertTrue(snap["pods"][1]["terminating"])
        self.assertEqual(snap["pods"][0]["job"], "install-r2")
        self.assertTrue(snap["installer_complete"])
        self.assertEqual(lib.check_quiesced(snap, {"installer_job": "install-r2"}, None,
                                            {"specpulse-hosted-app": "r", "specpulse-hosted-identity": None,
                                             "specpulse-hosted-install": None}),
                         ["attachment-before-copy-pod"])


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

    def test_age_failure_and_deadline_are_refused(self):
        with self.assertRaises(capture.CaptureError):
            self.cap(self.producer("PT < SRC"), age="false")
        with self.assertRaises(capture.CaptureError) as cm:
            self.cap(["sh", "-c", "exec sleep 30"], ttl=1)
        self.assertEqual(str(cm.exception), "deadline")
        self.assertEqual(self.staged(), [])

    def test_corrupt_last_chunk_fails_even_when_the_consumer_stops_early(self):
        rec = self.cap(self.producer("PT < SRC"))
        path = self.staging / "pg.age"
        raw = bytearray(path.read_bytes())
        raw[-1] ^= 1
        path.write_bytes(bytes(raw))
        codes = capture.relay_authenticated(["age", "-d", "-i", str(self.idfile)],
                                            ["sh", "-c", "head -c 5 >/dev/null"], rec["plain_sha256"],
                                            rec["plain_bytes"], str(path))
        self.assertIn("decrypt-failed", codes)
        self.assertIn("plaintext-mismatch", codes)

    def test_relay_accepts_a_good_set_and_flags_an_early_stopping_consumer(self):
        rec = self.cap(self.producer("PT < SRC"))
        path = self.staging / "pg.age"
        sink = self.tmp / "sink"
        ok = capture.relay_authenticated(["age", "-d", "-i", str(self.idfile)], ["sh", "-c", "cat > %s" % sink],
                                         rec["plain_sha256"], rec["plain_bytes"], str(path))
        self.assertEqual(ok, [])
        self.assertEqual(sink.read_bytes(), self.data)
        early = capture.relay_authenticated(["age", "-d", "-i", str(self.idfile)], ["sh", "-c", "head -c 5 >/dev/null"],
                                            rec["plain_sha256"], rec["plain_bytes"], str(path))
        self.assertEqual(early, ["consumer-stopped-early"])
        wrong = capture.relay_authenticated(["age", "-d", "-i", str(self.other_id)], ["cat"],
                                            rec["plain_sha256"], rec["plain_bytes"], str(path))
        self.assertIn("decrypt-failed", wrong)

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
        self.assertIn("@sha256:", c["image"])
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

    def test_copy_pod_image_is_the_apps_digest(self):
        app = (REPO / "kubernetes/apps/specpulse-hosted/app/deployment.yaml").read_text()
        digest = (PKG / "templates/copy-pod.yaml").read_text().split("specpulse@")[1].split()[0]
        self.assertIn("specpulse@" + digest, app)
        drill = (PKG / "templates/drill-pod.yaml").read_text()
        self.assertEqual(drill.count("specpulse@" + digest), 2)

    def test_drill_namespace_denies_everything_and_scopes_the_data_client(self):
        ns, deny, sa, role, binding = self.docs("drill-namespace.yaml")
        self.assertEqual(ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"], "restricted")
        self.assertEqual(deny["spec"], {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})
        self.assertFalse(sa["automountServiceAccountToken"])
        self.assertEqual(lib.check_drill_role(role), [])
        self.assertEqual(binding["subjects"][0]["namespace"], "sp-restore-drill")

    def test_drill_pod_gates_containers_and_keeps_data_off_the_network_and_secrets(self):
        (pod,) = self.docs("drill-pod.yaml")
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
        for name in ("gate", "pgdata", "control", "secrets-web"):
            self.assertEqual(by[name]["medium"], "Memory", name)
        self.assertEqual(by["customers"]["medium"], "__CUSTOMERS_MEDIUM__")
        for c in spec["containers"]:
            sc = c["securityContext"]
            self.assertFalse(sc["allowPrivilegeEscalation"], c["name"])
            self.assertEqual(sc["capabilities"], {"drop": ["ALL"]}, c["name"])
            self.assertTrue(sc["runAsNonRoot"], c["name"])
            self.assertIn("limits", c["resources"], c["name"])
        self.assertEqual(spec["containers"][2]["image"].split("@")[0], "quay.io/keycloak/keycloak:26.7.5")

    def test_drill_keycloak_matches_the_live_pin(self):
        live = (REPO / "kubernetes/apps/specpulse-hosted/identity/keycloak.yaml").read_text()
        pin = [ln for ln in (PKG / "templates/drill-pod.yaml").read_text().splitlines() if "keycloak:26" in ln][0]
        self.assertIn(pin.split("image:")[1].strip(), live)

    def test_templates_are_in_no_flux_path(self):
        ks = (REPO / "kubernetes/apps/clusters/ai/specpulse-hosted.yaml").read_text()
        self.assertNotIn("specpulse_backup", ks)
        self.assertNotIn("backup", yaml.safe_dump([d["spec"]["path"] for d in yaml.safe_load_all(ks) if d]))
        self.assertFalse(list((REPO / "kubernetes/apps/specpulse-hosted").rglob("copy-pod*")))

    def test_recipients_file_is_absent_until_the_owner_generates_the_key(self):
        self.assertFalse((REPO / "kubernetes/apps/specpulse-hosted/backup/recipients.txt").exists())


class ContainerHygieneTests(unittest.TestCase):
    """The recipes that see plaintext or the key run with no logging, memory-backed scratch and no core dumps."""

    def test_wrapper_flags(self):
        text = (REPO / "scripts/specpulse-backup.sh").read_text()
        for role in ("keygen", "decryptor", "tooling"):
            self.assertIn("run_%s()" % role, text)
        self.assertEqual(text.count("--log-driver=none"), 1)  # one shared flag set, used by every role
        self.assertIn("--ulimit core=0", text)
        self.assertIn("--tmpfs", text)
        self.assertIn("10.251.", text)
        for role in ("keygen", "decryptor"):
            body = text.split("run_%s()" % role)[1].split("\n}\n")[0]
            self.assertIn("--network none", body)
        dec = text.split("run_decryptor()")[1].split("\n}\n")[0]
        self.assertNotIn("kubeconfig", dec)
        self.assertNotIn("$PWD", dec)


if __name__ == "__main__":
    unittest.main()
