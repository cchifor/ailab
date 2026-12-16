#!/usr/bin/env python3
"""Exercise the production publisher with pg_restore COPY format and adversarial artifacts.

Run: RELAY_NODE_BIN=/path/to/node python3 scripts/tests/test-relay-backup.py
Requires PyYAML and Node 22. test-relay-rollout-backup.py also exercises real
pg_dump/restore and DB roles under the deployment's pinned container images.
ArchiveSetTest drives archive-set.mjs, the matched archive set, against a real
publish.mjs generation and fixture archive files in store/ready and store/trash.
"""
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid
import yaml

REPO = Path(__file__).resolve().parents[2]
DOCS = list(yaml.safe_load_all((REPO / "kubernetes/apps/apps/relay/backup.yaml").read_text()))
CONFIG = next(d for d in DOCS if d["kind"] == "ConfigMap")["data"]
SCRIPT = CONFIG["publish.mjs"]
ROLLOUT_SCRIPT = CONFIG["rollout-publish.mjs"]
ARCHIVE_SET_SCRIPT = CONFIG["archive-set.mjs"]
NODE = os.environ.get("RELAY_NODE_BIN", "node")
# agent_archives at Relay v0.23.0 (migrations 113-115); archive-set.mjs reads the column list from the COPY header.
ARCHIVE_COLUMNS = [
    "tenant_id", "id", "worker_id", "environment_id", "installation_id", "connector_id", "generation", "authority_epoch",
    "workload_id", "storage_id", "reason", "state", "failure_code", "captured_at", "chunk_bytes", "max_stream_bytes",
    "received_bytes", "next_chunk", "stream_bytes", "stream_sha256", "stored_bytes", "allowance_bytes", "reserved_bytes",
    "replaces_archive_id", "begin_digest", "complete_digest", "summary", "created_at", "last_chunk_at", "completed_at",
    "settled_at", "deleted_at", "deleted_by", "seal_attempts", "next_seal_at",
]
# Test-only preload (node --require) for archive-set.mjs. It replaces fs/promises functions, then re-syncs the ESM
# bindings. CAPACITY > 0 makes statfs report a volume of CAPACITY bytes holding what is under the set root. KILL_AT
# ends the run at one step, as an eviction or a node crash would:
#   copy     the first archive file created in its staging tree
#   publish  just before its staging tree is renamed to the set
#   prune    just after that rename, before the previous set is removed
#   delete   partway through deleting the previous set, after its rename to .trash-<name>
FAULTS = r"""
const fs = require('node:fs'), fsp = require('node:fs/promises'), path = require('node:path');
const { syncBuiltinESMExports } = require('node:module');
const CAPACITY = %(capacity)d, KILL_AT = %(kill_at)s, SET = /^20[0-9]{6}T[0-9]{6}Z-/;
const sets = process.env.SET_ROOT;
const used = dir => fs.readdirSync(dir, { withFileTypes: true }).reduce((sum, entry) => {
  const item = path.join(dir, entry.name);
  return sum + (entry.isDirectory() ? used(item) : entry.isFile() ? fs.lstatSync(item).size : 0);
}, 0);
// An immediate exit: no catch or finally runs, as with SIGKILL (which node cannot send itself as a container's PID 1).
const die = () => process.exit(137);
const original = { open: fsp.open, rename: fsp.rename, rm: fsp.rm };
let published = false;
if (CAPACITY) fsp.statfs = async () => ({ bsize: 1, bavail: Math.max(0, CAPACITY - used(sets)) });
fsp.open = async (file, ...rest) => {
  const handle = await original.open(file, ...rest);
  if (KILL_AT === 'copy' && /\/\.staging-[^/]+\/archives\/[^/]+\.tar\.gz$/.test(String(file))) die();
  return handle;
};
fsp.rename = async (from, to) => {
  const publishing = path.basename(String(from)).startsWith('.staging-') && SET.test(path.basename(String(to)));
  if (KILL_AT === 'publish' && publishing) die();
  await original.rename(from, to);
  if (publishing) published = true;
  if (KILL_AT === 'prune' && publishing) die();
};
fsp.rm = async (target, options) => {
  if (KILL_AT === 'delete' && published && path.basename(String(target)).startsWith('.trash-2')) {
    fs.rmSync(path.join(String(target), 'COMPLETE'));
    fs.rmSync(path.join(String(target), 'archives'), { recursive: true });
    die();
  }
  return original.rm(target, options);
};
syncBuiltinESMExports();
"""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def copy_field(value):
    return value.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


class PublisherTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="relay-backup-test-")
        self.root = Path(self.temp.name)
        self.dumps = self.root / "dumps"
        self.artifacts = self.root / "artifacts"
        self.dumps.mkdir()
        self.artifacts.mkdir()
        self.script = self.root / "publish.mjs"
        self.script.write_text(SCRIPT)
        self.manifest = {"id": "example", "version": "2.0.0", "description": "tab\tline\npath\\quoted\""}
        self.previous = {"id": "example", "version": "1.0.0", "description": "old"}
        self.sha = self.artifact(self.manifest, "export default () => {};\n")
        self.old_sha = self.artifact(self.previous, "export default () => 1;\n")

    def tearDown(self):
        self.temp.cleanup()

    def artifact(self, manifest, source):
        sha = hashlib.sha256((canonical(manifest) + "\n" + source).encode()).hexdigest()
        path = self.artifacts / sha
        path.mkdir()
        (path / "index.mjs").write_text(source)
        return sha

    def prepare(self, uid, empty=False):
        stage = self.dumps / (".staging-" + uid)
        stage.mkdir()
        (stage / "relay.dump").write_bytes(b"archive fixture")
        (stage / "relay.toc").write_text("toc fixture\n")
        row = "\t".join([
            self.sha, copy_field(json.dumps(self.manifest)),
            copy_field(json.dumps({"sha256": self.old_sha, "manifest": self.previous})),
        ])
        sql = "COPY public.plugin_states (sha256, manifest, previous) FROM stdin;\n"
        sql += "" if empty else row + "\n"
        sql += "\\.\n"
        (stage / "plugin-states.sql").write_text(sql)
        return stage

    def publish(self, uid):
        return subprocess.run(
            [NODE, str(self.script)],
            env={**os.environ, "DUMP_ROOT": str(self.dumps), "ARTIFACT_ROOT": str(self.artifacts), "POD_UID": uid},
            capture_output=True, text=True,
        )

    def completed(self):
        return [p for p in self.dumps.iterdir() if (p / "COMPLETE").is_file()]

    def test_snapshot_current_and_previous_files_survive_source_removal(self):
        self.prepare("good")
        result = self.publish("good")
        self.assertEqual(result.returncode, 0, result.stderr)
        generation, = self.completed()
        metadata = json.loads((generation / "recovery.json").read_text())
        self.assertEqual(set(metadata["artifactHashes"]), {self.sha, self.old_sha})
        self.assertEqual(metadata["pluginRows"], 1)
        shutil.rmtree(self.artifacts)
        for line in (generation / "SHA256SUMS").read_text().splitlines():
            digest, name = line.split("  ")
            self.assertEqual(hashlib.sha256((generation / name).read_bytes()).hexdigest(), digest)
        self.assertEqual(json.loads((generation / "plugins" / self.sha / "manifest.json").read_text()), self.manifest)

    def test_corrupt_or_missing_previous_artifact_never_publishes_or_prunes(self):
        self.prepare("good")
        self.assertEqual(self.publish("good").returncode, 0)
        (self.artifacts / self.old_sha / "index.mjs").write_text("corrupted")
        stage = self.prepare("corrupt")
        self.assertNotEqual(self.publish("corrupt").returncode, 0)
        self.assertFalse(stage.exists())
        (self.artifacts / self.old_sha / "index.mjs").unlink()
        stage = self.prepare("missing")
        self.assertNotEqual(self.publish("missing").returncode, 0)
        self.assertFalse(stage.exists())
        self.assertEqual(len(self.completed()), 1)

    def test_empty_registry_and_retention(self):
        for i in range(8):
            self.prepare("retention-" + str(i), empty=True)
            result = self.publish("retention-" + str(i))
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.completed()), 7)
        for generation in self.completed():
            self.assertEqual(json.loads((generation / "recovery.json").read_text())["artifactHashes"], [])


class RolloutPublisherTest(PublisherTest):
    """The same publisher invariants plus init-container failure/retry semantics."""

    def setUp(self):
        super().setUp()
        self.gate = self.root / "rollout-publish.mjs"
        self.gate.write_text(ROLLOUT_SCRIPT)
        self.receipt = self.root / "receipt.json"

    def publish(self, uid):
        return subprocess.run(
            [NODE, str(self.gate)],
            env={**os.environ, "DUMP_ROOT": str(self.dumps), "ARTIFACT_ROOT": str(self.artifacts),
                 "POD_UID": uid, "BACKUP_PUBLISHER": str(self.script), "BACKUP_RECEIPT": str(self.receipt)},
            capture_output=True, text=True,
        )

    def test_failed_artifact_publication_preserves_snapshot_for_same_pod_retry(self):
        self.prepare("retry")
        artifact = self.artifacts / self.old_sha / "index.mjs"
        original = artifact.read_bytes()
        artifact.unlink()
        failed = self.publish("retry")
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(self.receipt.exists())
        saved = self.dumps / ".rollout-source-retry"
        self.assertEqual((saved / "relay.dump").read_bytes(), b"archive fixture")
        self.assertTrue((saved / "plugin-states.sql").is_file())
        artifact.write_bytes(original)
        recovered = self.publish("retry")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertFalse(saved.exists())
        self.assertEqual(len(self.completed()), 1)
        proof = json.loads(self.receipt.read_text())
        self.assertEqual(proof["podUid"], "retry")
        self.assertEqual(proof["dumpSha256"], hashlib.sha256(b"archive fixture").hexdigest())

    def test_retry_after_publication_reuses_verified_generation_without_pruning_again(self):
        self.prepare("idempotent")
        self.assertEqual(self.publish("idempotent").returncode, 0)
        proof = self.receipt.read_text()
        shutil.rmtree(self.artifacts)
        self.receipt.unlink()
        result = self.publish("idempotent")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.receipt.read_text(), proof)
        self.assertEqual(len(self.completed()), 1)

    def test_corrupt_completed_generation_blocks_retry_and_clears_old_receipt(self):
        self.prepare("tamper")
        self.assertEqual(self.publish("tamper").returncode, 0)
        generation, = self.completed()
        (generation / "relay.dump").write_bytes(b"corrupted archive")
        failed = self.publish("tamper")
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(self.receipt.exists())
        self.assertTrue(generation.exists())

    def test_receipt_from_another_pod_cannot_satisfy_the_backup_gate(self):
        self.prepare("other-pod")
        self.assertEqual(self.publish("other-pod").returncode, 0)
        # A suffix match would accidentally accept other-pod when current UID is pod.
        failed = self.publish("pod")
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(self.receipt.exists())

    def test_failed_publisher_error_survives_a_corrupt_publication_probe(self):
        self.prepare("failed-publisher")
        self.script.write_text(
            "import { mkdir } from 'node:fs/promises';\n"
            "import { join } from 'node:path';\n"
            "await mkdir(join(process.env.DUMP_ROOT, '20261003T120000Z-' + process.env.POD_UID));\n"
            "console.error('Original publisher failure'); process.exit(42);\n"
        )
        failed = self.publish("failed-publisher")
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(self.receipt.exists())
        self.assertIn("Post-failure backup verification:", failed.stderr)
        self.assertIn("Original publisher failure", failed.stderr)
        self.assertIn("status: 42", failed.stderr)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


class ArchiveSetTest(unittest.TestCase):
    """archive-set.mjs: one verified matched set per run, published with one rename; every failure keeps the
    previous set byte for byte and leaves no staging tree, and a run killed at any step is healed by the next. The
    CronJob runs the script under flock (one publisher at a time); these runs are sequential, and
    test-relay-rollout-backup.py checks the lock itself under the pinned image."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="relay-archive-set-test-")
        self.root = Path(self.temp.name)
        self.dumps, self.artifacts, self.sets, self.rows_dir = (self.root / n for n in ("dumps", "artifacts", "set", "rows"))
        self.store = self.root / "agent-archives" / "store"
        for path in (self.dumps, self.artifacts, self.sets, self.rows_dir):
            path.mkdir()
        # The set root is a fresh ext4 volume's root, as relay-archive-backup's is: the script must leave lost+found be.
        (self.sets / "lost+found").mkdir(mode=0o700)
        for area in ("staging", "sealing", "ready", "trash"):
            (self.store / area).mkdir(parents=True, mode=0o700)
        self.publisher = self.root / "publish.mjs"
        self.publisher.write_text(SCRIPT)
        self.script = self.root / "archive-set.mjs"
        self.script.write_text(ARCHIVE_SET_SCRIPT)
        self.tenant = str(uuid.uuid4())
        self.rows = []

    def tearDown(self):
        self.temp.cleanup()

    def archive(self, area="ready", state="ready", size=8192, **overrides):
        """A gzip'd stream in store/<area> (None: no file) and its agent_archives row."""
        data = os.urandom(size // 2) + bytes(size - size // 2)
        body = gzip.compress(data, mtime=0)
        storage = str(uuid.uuid4())
        row = {c: None for c in ARCHIVE_COLUMNS}
        row.update(
            tenant_id=self.tenant, id=str(uuid.uuid4()), worker_id=str(uuid.uuid4()), environment_id=str(uuid.uuid4()),
            installation_id=str(uuid.uuid4()), connector_id=str(uuid.uuid4()), generation="1", authority_epoch="1",
            workload_id=str(uuid.uuid4()), storage_id=storage, reason="periodic", state=state,
            captured_at="2026-12-15 00:00:00.123+00", chunk_bytes="8388608", max_stream_bytes="1073741824",
            received_bytes=str(len(data)), next_chunk="1", stream_bytes=str(len(data)), stream_sha256=sha256(data),
            stored_bytes=str(len(body)) if state == "ready" else "0", allowance_bytes="0", reserved_bytes=str(len(data)),
            begin_digest="a" * 64, summary=json.dumps({"files": 3, "note": "tab\there\nline \\ slash"}),
            created_at="2026-12-15 00:00:00+00", seal_attempts="0")
        row.update(overrides)
        if area:
            path = self.store / area / (storage + ".tar.gz")
            path.write_bytes(body)
            path.chmod(0o600)
            old = time.time() - 7200
            os.utime(path, (old, old))
        self.rows.append(row)
        return row, body

    def copy_sql(self, rows=None, columns=ARCHIVE_COLUMNS):
        """pg_restore --data-only --table=agent_archives output, as PostgreSQL 17.12 writes it."""
        lines = ["--", "-- PostgreSQL database dump", "--", "", "\\restrict 0123456789abcdef", "",
                 "-- Dumped from database version 17.12", "-- Dumped by pg_dump version 17.12", "",
                 "SET statement_timeout = 0;", "SELECT pg_catalog.set_config('search_path', '', false);", "",
                 "--", "-- Data for Name: agent_archives; Type: TABLE DATA; Schema: public; Owner: relay_migrator", "--", "",
                 "COPY public.agent_archives (" + ", ".join(columns) + ") FROM stdin;"]
        for row in self.rows if rows is None else rows:
            lines.append("\t".join("\\N" if row.get(c) is None else copy_field(row[c]) for c in columns))
        lines += ["\\.", "", "", "--", "-- PostgreSQL database dump complete", "--", "", "\\unrestrict 0123456789abcdef", ""]
        return "\n".join(lines)

    def generation(self, uid):
        """A real database generation from the unchanged publish.mjs, as the artifacts init container writes it."""
        stage = self.dumps / (".staging-" + uid)
        stage.mkdir()
        (stage / "relay.dump").write_bytes(b"archive fixture " + uid.encode())
        (stage / "relay.toc").write_text("toc fixture\n")
        (stage / "plugin-states.sql").write_text("COPY public.plugin_states (sha256, manifest, previous) FROM stdin;\n\\.\n")
        result = subprocess.run([NODE, str(self.publisher)], capture_output=True, text=True,
                                env={**os.environ, "DUMP_ROOT": str(self.dumps), "ARTIFACT_ROOT": str(self.artifacts), "POD_UID": uid})
        self.assertEqual(result.returncode, 0, result.stderr)
        published, = [p for p in self.dumps.iterdir() if p.name.endswith("-" + uid) and not p.name.startswith(".")]
        # Runs in one second would order by pod UID; give each generation its own later timestamp instead.
        self.clock = getattr(self, "clock", 0) + 1
        name = "20261215T%06dZ-%s" % (self.clock, uid)
        published.rename(self.dumps / name)
        return name

    def extract(self, uid, generation, sql=None):
        """What archive-rows.sh leaves in /tmp/archive-rows for this pod."""
        shutil.rmtree(self.rows_dir)
        self.rows_dir.mkdir()
        (self.rows_dir / "agent-archives.sql").write_text(self.copy_sql() if sql is None else sql)
        (self.rows_dir / "relay.dump.sha256").write_text(sha256((self.dumps / generation / "relay.dump").read_bytes()) + "\n")
        (self.rows_dir / "generation").write_text(generation + "\n")

    def run_set(self, uid, capacity=0, kill_at=None, **env):
        preload = []
        if capacity or kill_at:
            faults = self.root / ("faults-" + uid + ".cjs")
            faults.write_text(FAULTS % {"capacity": capacity, "kill_at": json.dumps(kill_at)})
            preload = ["--require", str(faults)]
        return subprocess.run([NODE, *preload, str(self.script)], capture_output=True, text=True, env={
            **os.environ, "POD_UID": uid, "DUMP_ROOT": str(self.dumps), "ARCHIVE_ROOT": str(self.store.parent),
            "SET_ROOT": str(self.sets), "ROWS_DIR": str(self.rows_dir), **env})

    def capture(self, uid, sql=None, capacity=0, kill_at=None, **env):
        generation = self.generation(uid)
        self.extract(uid, generation, sql)
        return generation, self.run_set(uid, capacity, kill_at, **env)

    def published(self):
        return sorted(p.name for p in self.sets.iterdir() if (p / "COMPLETE").is_file() and not p.name.startswith("."))

    def tree(self, path):
        return {str(p.relative_to(path)): (sha256(p.read_bytes()), p.stat().st_mode & 0o7777, int(p.stat().st_mtime))
                for p in sorted(path.rglob("*")) if p.is_file()}

    def assert_verified(self, generation):
        top = self.sets / generation
        listed = {}
        for line in (top / "SHA256SUMS").read_text().splitlines():
            digest, name = line.split("  ")
            listed[name] = digest
            self.assertEqual(sha256((top / name).read_bytes()), digest, name)
        files = {str(p.relative_to(top)) for p in top.rglob("*") if p.is_file()} - {"SHA256SUMS", "COMPLETE"}
        self.assertEqual(set(listed), files)
        for line in (top / "db" / "SHA256SUMS").read_text().splitlines():
            digest, name = line.split("  ")
            self.assertEqual(sha256((top / "db" / name).read_bytes()), digest, name)
        manifest = json.loads((top / "archives.json").read_text())
        self.assertEqual((top / "COMPLETE").read_text(), manifest["createdAt"] + "\n")
        self.assertEqual(manifest["generation"], generation)
        self.assertEqual(manifest["dumpSha256"], sha256((top / "db" / "relay.dump").read_bytes()))
        return manifest

    def assert_kept(self, before, previous):
        """The run failed, published nothing and left the previous set and no staging tree."""
        self.assertEqual(self.published(), [previous])
        self.assertEqual(self.tree(self.sets / previous), before)
        self.assertEqual([p.name for p in self.sets.iterdir() if p.name.startswith(".staging-")], [])

    def baseline(self, size=8192):
        """A first published set, the 'previous set' every failure must keep."""
        self.archive(size=size)
        previous, result = self.capture("first")
        self.assertEqual(result.returncode, 0, result.stderr)
        return previous, self.tree(self.sets / previous)

    def entries(self):
        return sorted(p.name for p in self.sets.iterdir())

    def kill_then_retry(self, step):
        """Kill a run at `step`, then retry on a volume that holds two sets but not three: the retry must finish what
        the killed run left and publish, never block on it."""
        previous, before = self.baseline(size=65536)
        size = sum(p.stat().st_size for p in (self.sets / previous).rglob("*") if p.is_file())
        killed, result = self.capture("killed", kill_at=step)
        self.assertNotEqual(result.returncode, 0, step)
        left = self.entries()
        staged = sorted(str(p.relative_to(self.sets)) for p in self.sets.glob(".staging-killed/*"))
        retried, result = self.capture("retry", capacity=int(2.5 * size), SET_MARGIN_BYTES="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.entries(), [retried, "lost+found"])
        self.assertEqual(self.assert_verified(retried)["readyRows"], 1)
        return previous, killed, left, staged, result.stdout

    def test_each_source_is_copied_verified_and_published_as_one_set(self):
        ready, ready_body = self.archive("ready")
        moved, moved_body = self.archive("trash")  # rotated between the dump and the copy
        self.archive(None, state="deleted", stream_sha256=None, stream_bytes=None)
        self.archive(None, state="uploading", stream_sha256=None, stream_bytes=None)
        generation, result = self.capture("both")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 archives", result.stdout)
        self.assertEqual(self.published(), [generation])
        manifest = self.assert_verified(generation)
        self.assertEqual((manifest["rows"], manifest["readyRows"], manifest["sources"]), (4, 2, {"ready": 1, "trash": 1}))
        by_storage = {a["storage_id"]: a for a in manifest["archives"]}
        self.assertEqual(set(by_storage), {ready["storage_id"], moved["storage_id"]})
        self.assertEqual(by_storage[moved["storage_id"]]["source"], "trash")
        self.assertEqual(by_storage[ready["storage_id"]]["stream_sha256"], ready["stream_sha256"])
        self.assertEqual(by_storage[ready["storage_id"]]["id"], ready["id"])
        for row, body, area in ((ready, ready_body, "ready"), (moved, moved_body, "trash")):
            copy = self.sets / generation / "archives" / (row["storage_id"] + ".tar.gz")
            source = self.store / area / (row["storage_id"] + ".tar.gz")
            self.assertEqual(copy.read_bytes(), body)
            self.assertEqual(copy.stat().st_mode & 0o7777, 0o600)
            self.assertEqual(int(copy.stat().st_mtime), int(source.stat().st_mtime))  # retention's orphan grace reads it
            self.assertEqual(by_storage[row["storage_id"]]["sha256"], sha256(body))
        for name in ("relay.dump", "relay.toc", "recovery.json", "SHA256SUMS", "COMPLETE"):
            self.assertEqual((self.sets / generation / "db" / name).read_bytes(), (self.dumps / generation / name).read_bytes())
        self.assertEqual([p.name for p in self.sets.iterdir() if p.name.startswith(".")], [])

    def test_next_set_replaces_the_previous_only_after_publication(self):
        previous, _ = self.baseline()
        self.archive("ready")
        generation, result = self.capture("second")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Removed the previous set " + previous, result.stdout)
        self.assertEqual(self.published(), [generation])
        self.assertEqual(self.assert_verified(generation)["readyRows"], 2)

    def test_missing_file_fails_and_keeps_the_previous_set(self):
        previous, before = self.baseline()
        self.archive(None)  # ready in the dump, gone from ready and trash (two rotations in the gap)
        _, result = self.capture("missing")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Archive file missing for ready row", result.stderr)
        self.assert_kept(before, previous)

    def test_size_length_digest_and_gzip_mismatches_fail_and_keep_the_previous_set(self):
        previous, before = self.baseline()
        cases = {
            "size": lambda row, path: row.update(stored_bytes=str(int(row["stored_bytes"]) + 1)),
            "length": lambda row, path: row.update(stream_bytes=str(int(row["stream_bytes"]) - 512)),
            "digest": lambda row, path: row.update(stream_sha256="0" * 64),
            "gzip": lambda row, path: path.write_bytes(path.read_bytes()[:10] + bytes(len(path.read_bytes()) - 10)),
        }
        for kind, corrupt in cases.items():
            with self.subTest(kind=kind):
                self.rows = self.rows[:1]
                row, _ = self.archive("ready")
                path = self.store / "ready" / (row["storage_id"] + ".tar.gz")
                corrupt(row, path)
                path.chmod(0o600)
                _, result = self.capture("mismatch-" + kind)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Archive " + kind + " mismatch: " + row["storage_id"], result.stderr)
                self.assert_kept(before, previous)

    def test_malformed_copy_sections_and_unsafe_ids_fail_and_keep_the_previous_set(self):
        previous, before = self.baseline()
        row, _ = self.archive("ready")
        good = self.copy_sql()
        header = "COPY public.agent_archives (" + ", ".join(ARCHIVE_COLUMNS) + ") FROM stdin;"
        cases = {
            "no section": (good.replace(header, "-- nothing restored"), "Incomplete archive COPY section"),
            "truncated": (good[:good.index("\\.\n")].rstrip("\n"), "Incomplete archive COPY section"),
            "no terminator": (good.replace("\\.\n", ""), "Invalid archive COPY row"),
            "short row": (good.replace("\t" + row["storage_id"] + "\t", "\t"), "Invalid archive COPY row"),
            "two sections": (good + "\n" + header + "\n\\.\n", "Duplicate archive COPY section"),
            "other table": (good.replace("public.agent_archives (", "public.agent_git_access ("), "Unexpected COPY section"),
            "missing column": (self.copy_sql(columns=[c for c in ARCHIVE_COLUMNS if c != "stream_sha256"]),
                               "Archive COPY section lacks stream_sha256"),
            "traversal id": (self.copy_sql(rows=[{**row, "storage_id": "../../../etc/passwd"}]), "Unsafe archive storage id"),
            "uppercase id": (self.copy_sql(rows=[{**row, "storage_id": row["storage_id"].upper()}]), "Unsafe archive storage id"),
            "unsafe non-ready id": (self.copy_sql(rows=[row, {**row, "state": "deleted", "storage_id": "x/../y"}]),
                                    "Unsafe archive storage id"),
            "duplicate id": (self.copy_sql(rows=[row, {**row, "id": str(uuid.uuid4())}]), "Duplicate archive storage id"),
            "bad size": (self.copy_sql(rows=[{**row, "stored_bytes": "-1"}]), "Invalid archive stored_bytes"),
            "null digest": (self.copy_sql(rows=[{**row, "stream_sha256": None}]), "Invalid archive stream_sha256"),
        }
        for name, (sql, message) in cases.items():
            with self.subTest(case=name):
                _, result = self.capture("malformed-" + name.replace(" ", "-"), sql=sql)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assert_kept(before, previous)

    def test_symlinked_or_hard_linked_archive_files_are_refused(self):
        previous, before = self.baseline()
        for kind in ("symlink", "hardlink"):
            with self.subTest(kind=kind):
                self.rows = self.rows[:1]
                row, body = self.archive(None)
                outside = self.root / (kind + ".tar.gz")
                outside.write_bytes(body)
                outside.chmod(0o600)
                target = self.store / "ready" / (row["storage_id"] + ".tar.gz")
                (os.symlink if kind == "symlink" else os.link)(outside, target)
                _, result = self.capture("linked-" + kind)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ELOOP" if kind == "symlink" else "Unsafe archive file", result.stderr)
                self.assert_kept(before, previous)
                target.unlink()

    def test_rows_must_come_from_this_pods_verified_generation(self):
        previous, before = self.baseline()
        self.archive("ready")
        other = self.generation("other-pod")
        mine = self.generation("mine")
        self.extract("mine", other)
        result = self.run_set("mine")
        self.assertIn("do not come from this pod's generation", result.stderr)
        self.assert_kept(before, previous)
        self.extract("mine", mine)
        (self.rows_dir / "relay.dump.sha256").write_text("0" * 64 + "\n")
        result = self.run_set("mine")
        self.assertIn("The copied dump is not the one the rows came from", result.stderr)
        self.assert_kept(before, previous)
        self.extract("mine", mine)
        (self.dumps / mine / "relay.toc").write_text("changed after publication\n")
        result = self.run_set("mine")
        self.assertIn("Database generation checksum mismatch", result.stderr)
        self.assert_kept(before, previous)

    def test_killed_mid_copy_then_retry(self):
        previous, _, left, staged, log = self.kill_then_retry("copy")
        self.assertEqual((left, staged), ([".staging-killed", previous, "lost+found"], [".staging-killed/archives"]))
        self.assertIn("Removed .staging-killed, the staging tree of an interrupted run", log)

    def test_killed_before_the_publish_rename_then_retry(self):
        # A complete staging tree, about one set, beside the previous set: the retry only fits once it is gone.
        previous, _, left, staged, log = self.kill_then_retry("publish")
        self.assertEqual(left, [".staging-killed", previous, "lost+found"])
        self.assertEqual(staged, [".staging-killed/" + n for n in ("COMPLETE", "SHA256SUMS", "archives", "archives.json", "db")])
        self.assertIn("Removed .staging-killed, the staging tree of an interrupted run", log)

    def test_killed_between_the_rename_and_the_prune_then_retry(self):
        # Two complete sets on a volume with room for one more set's worth only: without the reconcile, the fit check
        # would refuse every later run.
        previous, killed, left, _, log = self.kill_then_retry("prune")
        self.assertEqual(left, [previous, killed, "lost+found"])
        self.assertIn("Removed the superseded set " + previous + " (kept " + killed + ")", log)
        self.assertIn("Removed the previous set " + killed, log)

    def test_killed_partway_through_deleting_the_previous_set_then_retry(self):
        previous, killed, left, _, log = self.kill_then_retry("delete")
        self.assertEqual(left, [".trash-" + previous, killed, "lost+found"])  # never a damaged set under its own name
        self.assertIn("Removed .trash-" + previous + ", a deletion an interrupted run left", log)

    def test_damaged_or_incomplete_newer_sets_are_removed_and_the_newest_usable_kept(self):
        previous, before = self.baseline()
        damaged = {
            # The markers disagree: a copied set under another name.
            "20991231T235959Z-renamed": lambda top: None,
            # A listed archive is gone.
            "20991231T235958Z-missing": lambda top: next((top / "archives").iterdir()).unlink(),
            # No COMPLETE: never published.
            "20991231T235957Z-incomplete": lambda top: (top / "COMPLETE").unlink(),
        }
        for name, damage in damaged.items():
            shutil.copytree(self.sets / previous, self.sets / name)
            if name != "20991231T235959Z-renamed":
                manifest = json.loads((self.sets / name / "archives.json").read_text())
                (self.sets / name / "archives.json").write_text(json.dumps({**manifest, "generation": name}))
            damage(self.sets / name)
        self.archive("ready")
        generation, result = self.capture("after-damage")
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in damaged:
            self.assertIn("Removed " + name + ", an incomplete or damaged set", result.stdout)
        self.assertIn("Removed the previous set " + previous, result.stdout)
        self.assertEqual(self.entries(), [generation, "lost+found"])

    def test_an_already_published_or_newer_set_ends_the_run_without_changes(self):
        self.archive("ready")
        older = self.generation("older")
        newer, result = self.capture("newer")
        self.assertEqual(result.returncode, 0, result.stderr)
        before = self.tree(self.sets / newer)
        result = self.run_set("newer")  # the same pod again
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("This pod's set " + newer + " is already published; nothing to do", result.stdout)
        self.extract("older", older)  # a run whose dump is older than the published set
        result = self.run_set("older")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("A newer set " + newer + " is already published; nothing to do", result.stdout)
        self.assertEqual((self.entries(), self.tree(self.sets / newer)), ([newer, "lost+found"], before))

    def test_set_that_would_not_fit_beside_the_previous_one_is_refused(self):
        previous, before = self.baseline()
        self.archive("ready")
        _, result = self.capture("too-big", SET_MARGIN_BYTES=str(2 ** 52))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Refusing: the new set needs", result.stderr)
        self.assertIn("The previous set is kept", result.stderr)
        self.assert_kept(before, previous)
        retried, result = self.capture("fits")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.published(), [retried])

    def test_a_dump_without_ready_rows_still_publishes_its_database(self):
        self.archive(None, state="failed", stream_sha256=None, stream_bytes=None, failure_code="store-error")
        generation, result = self.capture("empty")
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = self.assert_verified(generation)
        self.assertEqual((manifest["readyRows"], manifest["archives"]), (0, []))


class RolloutWiringTest(unittest.TestCase):
    def test_backup_gates_migration_without_exposing_credentials_to_runtime(self):
        docs = list(yaml.safe_load_all((REPO / "kubernetes/apps/apps/relay/relay.yaml").read_text()))
        deployment = next(d for d in docs if d["kind"] == "Deployment")
        self.assertEqual(deployment["spec"]["replicas"], 1)
        self.assertEqual(deployment["spec"]["strategy"]["type"], "Recreate")
        pod = deployment["spec"]["template"]["spec"]
        self.assertEqual(pod["securityContext"]["runAsUser"], 1000)
        self.assertFalse(pod["automountServiceAccountToken"])
        # From Relay v0.25.0 the session-release-floor gate is mandatory, after the backups and before migrate.
        release = deployment["spec"]["template"]["metadata"]["annotations"]["chifor.me/release"]
        version = re.fullmatch(r"relay-(\d+)\.(\d+)\.(\d+)-release-\d+", release)
        self.assertIsNotNone(version, release)
        # The image is pinned by digest: tie it to the annotation through the observer's release receipts, so a
        # stale annotation cannot make the gate optional for a newer image.
        receipts = json.loads((REPO / "scripts/relay-phase-a/observer-config.json").read_text())["hub"]["receipts"]
        image_releases = [r["release"] for r in receipts if r["imageDigest"] == pod["initContainers"][-1]["image"].split("@", 1)[1]]
        self.assertEqual(image_releases, ["v" + ".".join(version.groups())], release)
        floor_required = (int(version[1]), int(version[2])) >= (0, 25)
        self.assertEqual([c["name"] for c in pod["initContainers"]],
                         ["backup-database", "backup-artifacts", *(["session-release-floor"] if floor_required else []), "migrate"])
        database, artifacts, migrate = pod["initContainers"][0], pod["initContainers"][1], pod["initContainers"][-1]
        if floor_required:
            floor = pod["initContainers"][2]
            # The gate runs the same pinned image with the owner connection, never the runtime's secrets, and is
            # hardened exactly like migrate.
            self.assertEqual(floor["image"], migrate["image"])
            self.assertEqual(floor["command"], ["node", "dist/scripts/check-session-release-floor.js"])
            self.assertEqual(floor["envFrom"], [{"secretRef": {"name": "relay-migrations"}}])
            self.assertEqual(floor["securityContext"], migrate["securityContext"])
            self.assertEqual(floor["securityContext"], {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                        "capabilities": {"drop": ["ALL"]}})
            self.assertIn({"name": "tmp", "mountPath": "/tmp"}, floor["volumeMounts"])
        self.assertEqual(database["envFrom"], [{"secretRef": {"name": "relay-backup"}}])
        self.assertNotIn("envFrom", artifacts)
        self.assertTrue(next(v for v in artifacts["volumeMounts"] if v["name"] == "data")["readOnly"])
        self.assertIn("test -s /tmp/relay-pre-migration-backup.json", migrate["command"][-1])
        for container in [artifacts, migrate]:
            self.assertIn({"name": "tmp", "mountPath": "/tmp"}, container["volumeMounts"])
        self.assertIn({"name": "tmp", "emptyDir": {}}, pod["volumes"])
        config = next(d for d in DOCS if d["kind"] == "ConfigMap")
        volume = next(v for v in pod["volumes"] if v["name"] == "backup-scripts")
        self.assertEqual(volume["configMap"]["name"], config["metadata"]["name"])
        runtime = next(c for c in pod["containers"] if c["name"] == "relay")
        self.assertEqual(runtime["envFrom"], [{"secretRef": {"name": "relay-secrets"}}])
        self.assertNotIn("dumps", [v["name"] for v in runtime["volumeMounts"]])
        self.assertEqual(runtime["image"], migrate["image"])

    def test_archive_volumes(self):
        claims = {d["metadata"]["name"]: d for d in yaml.safe_load_all((REPO / "kubernetes/apps/apps/relay/storage.yaml").read_text())}
        archives, backup = claims["relay-agent-archives"], claims["relay-archive-backup"]
        self.assertEqual(archives["spec"]["resources"]["requests"]["storage"], "80Gi")
        self.assertEqual(backup["spec"]["resources"]["requests"]["storage"], "120Gi")
        for claim in (archives, backup):
            self.assertEqual(claim["spec"]["storageClassName"], "qnap-iscsi")
            self.assertEqual(claim["spec"]["accessModes"], ["ReadWriteOnce"])
            self.assertEqual(claim["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/prune"], "disabled")

    def test_archive_quotas_and_holder_mount(self):
        docs = list(yaml.safe_load_all((REPO / "kubernetes/apps/apps/relay/relay.yaml").read_text()))
        pod = next(d for d in docs if d["kind"] == "Deployment")["spec"]["template"]["spec"]
        runtime = next(c for c in pod["containers"] if c["name"] == "relay")
        env = {e["name"]: e.get("value") for e in runtime["env"]}
        # Whole bytes, as Relay's strict parser requires: 24 GiB, 48 GiB, 2 GiB.
        self.assertEqual(env["RELAY_AGENT_ARCHIVE_ENVIRONMENT_MAX_BYTES"], str(24 * 1024 ** 3))
        self.assertEqual(env["RELAY_AGENT_ARCHIVE_TENANT_MAX_BYTES"], str(48 * 1024 ** 3))
        self.assertEqual(env["RELAY_AGENT_ARCHIVE_FREE_FLOOR_BYTES"], str(2 * 1024 ** 3))
        # Only the credential-free holder mounts the set, read-only; the runtime never sees it.
        holder = next(c for c in pod["containers"] if c["name"] == "backup-holder")
        self.assertIn({"name": "archive-backup", "mountPath": "/archive-backup", "readOnly": True}, holder["volumeMounts"])
        self.assertNotIn("envFrom", holder)
        self.assertNotIn("archive-backup", [v["name"] for v in runtime["volumeMounts"]])
        volume = next(v for v in pod["volumes"] if v["name"] == "archive-backup")
        self.assertEqual(volume, {"name": "archive-backup", "persistentVolumeClaim": {"claimName": "relay-archive-backup"}})
        # The holder's claims are ReadWriteOnce, so their writer, the dump Job, must be pinned to this pod's node.
        hub = next(d for d in docs if d["kind"] == "Deployment")["spec"]["template"]["metadata"]["labels"]
        jobs = yaml.safe_load_all((REPO / "kubernetes/apps/apps/relay/backup.yaml").read_text())
        dump = next(d for d in jobs if d and d["kind"] == "CronJob" and d["metadata"]["name"] == "relay-postgres-dump")
        affinity = dump["spec"]["jobTemplate"]["spec"]["template"]["spec"]["affinity"]["podAffinity"]
        self.assertEqual(affinity["requiredDuringSchedulingIgnoredDuringExecution"],
                         [{"labelSelector": {"matchLabels": {"app": hub["app"]}}, "topologyKey": "kubernetes.io/hostname"}])

    def test_matched_set_job_wiring(self):
        cron = next(d for d in DOCS if d["kind"] == "CronJob")
        self.assertEqual((cron["spec"]["startingDeadlineSeconds"], cron["spec"]["concurrencyPolicy"]), (1800, "Forbid"))
        job = cron["spec"]["jobTemplate"]["spec"]
        # 00:15 + 30 min to start + 60 min: the set is still by 01:45, before Velero's 02:00 daily.
        self.assertEqual((job["activeDeadlineSeconds"], job["backoffLimit"]), (3600, 1))
        template = job["template"]
        self.assertEqual(set(template["metadata"]["annotations"]["backup.velero.io/backup-volumes-excludes"].split(",")),
                         {"dumps", "artifacts", "agent-archives", "archive-backup"})
        pod = template["spec"]
        # The new ext4 root is root:root 0755. fsGroup makes it group-writable for uid 1000 on the first mount (the CSI
        # driver applies fsGroup to ReadWriteOnce volumes with an fsType), and no container overrides the uid or gid.
        self.assertEqual(pod["securityContext"], {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000,
                                                  "fsGroupChangePolicy": "OnRootMismatch",
                                                  "seccompProfile": {"type": "RuntimeDefault"}})
        for container in pod["initContainers"] + pod["containers"]:
            self.assertFalse({"runAsUser", "runAsGroup", "runAsNonRoot"} & set(container.get("securityContext", {})))
        self.assertEqual([c["name"] for c in pod["initContainers"]], ["database", "artifacts", "archive-rows"])
        self.assertEqual([c["name"] for c in pod["containers"]], ["archives"])
        database, artifacts, rows = pod["initContainers"]
        archives, = pod["containers"]
        self.assertEqual(database["envFrom"], [{"secretRef": {"name": "relay-backup"}}])
        self.assertEqual(artifacts["command"], ["node", "/scripts/publish.mjs"])
        self.assertEqual(rows["command"], ["sh", "/scripts/archive-rows.sh"])
        # One publisher at a time: the kernel lock on the set volume's root, released when its holder dies.
        self.assertEqual(archives["command"], ["flock", "--verbose", "--timeout", "1200", "--conflict-exit-code", "75",
                                               "/set/.publish.lock", "node", "/scripts/archive-set.mjs"])
        self.assertEqual(rows["image"], database["image"])
        self.assertEqual(archives["image"], artifacts["image"])
        mounts = lambda c: {m["name"]: (m["mountPath"], m.get("readOnly", False)) for m in c["volumeMounts"]}
        for container in (artifacts, rows, archives):
            self.assertNotIn("envFrom", container)  # credential-free: only the database init holds relay-backup
            self.assertEqual([e["name"] for e in container["env"]], ["POD_UID"])
            self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(mounts(rows), {"dumps": ("/dumps", True), "scripts": ("/scripts", True), "tmp": ("/tmp", False)})
        self.assertEqual(mounts(archives), {"dumps": ("/dumps", True), "agent-archives": ("/agent-archives", True),
                                            "archive-backup": ("/set", False), "scripts": ("/scripts", True),
                                            "tmp": ("/tmp", False)})
        claims = {v["name"]: v.get("persistentVolumeClaim", {}).get("claimName") for v in pod["volumes"]}
        self.assertEqual((claims["agent-archives"], claims["archive-backup"]), ("relay-agent-archives", "relay-archive-backup"))
        self.assertIn("archive-rows.sh", CONFIG)

    def test_velero_skips_the_live_volumes_and_the_weekly_skips_the_set(self):
        claims = {d["metadata"]["name"]: d["metadata"]["labels"]
                  for d in yaml.safe_load_all((REPO / "kubernetes/apps/apps/relay/storage.yaml").read_text())}
        self.assertEqual(claims["relay-agent-archives"]["ailab.io/velero-skip"], "always")
        self.assertEqual(claims["relay-agent-git"]["ailab.io/velero-skip"], "always")
        self.assertEqual(claims["relay-archive-backup"]["ailab.io/velero-skip"], "weekly")
        for name in ("relay-data", "relay-postgres-dumps", "relay-postgres-data", "relay-releases"):
            self.assertNotIn("ailab.io/velero-skip", claims.get(name, {}))
        velero = REPO / "kubernetes/apps/backup/velero"
        policies = {d["metadata"]["name"]: yaml.safe_load(d["data"]["volume-policy.yaml"])["volumePolicies"]
                    for d in yaml.safe_load_all((velero / "volume-policy.yaml").read_text())}
        skipped = lambda name: [p["conditions"] for p in policies[name] if p["action"] == {"type": "skip"}]
        always, weekly = {"pvcLabels": {"ailab.io/velero-skip": "always"}}, {"pvcLabels": {"ailab.io/velero-skip": "weekly"}}
        self.assertIn(always, skipped("velero-volume-policy"))
        self.assertNotIn(weekly, skipped("velero-volume-policy"))
        self.assertEqual(skipped("velero-volume-policy-weekly"), skipped("velero-volume-policy") + [weekly])
        schedules = yaml.safe_load((velero / "helmrelease.yaml").read_text())["spec"]["values"]["schedules"]
        self.assertEqual(schedules["daily"]["template"]["resourcePolicy"], {"kind": "configmap", "name": "velero-volume-policy"})
        self.assertEqual(schedules["weekly"]["template"]["resourcePolicy"],
                         {"kind": "configmap", "name": "velero-volume-policy-weekly"})
        self.assertEqual(schedules["daily"]["template"]["ttl"], "168h")


DRILL = REPO / "scripts/relay-archive-restore-drill.sh"
# Velero's kinds, plural, singular and short. The cluster also serves backups.postgresql.cnpg.io, and kubectl resolves
# a bare "backup" to CloudNativePG's: the drill's first --from-backup run refused on 2026-12-15 with
# 'Error from server (NotFound): backups.postgresql.cnpg.io "relay-manual-202612151345" not found'.
VELERO_KINDS = {
    "backup", "backups", "restore", "restores", "schedule", "schedules", "backupstoragelocation", "backupstoragelocations",
    "bsl", "volumesnapshotlocation", "volumesnapshotlocations", "vsl", "podvolumebackup", "podvolumebackups",
    "podvolumerestore", "podvolumerestores", "backuprepository", "backuprepositories", "deletebackuprequest",
    "deletebackuprequests", "downloadrequest", "downloadrequests", "serverstatusrequest", "serverstatusrequests", "ssr",
    "dataupload", "datauploads", "datadownload", "datadownloads",
}
KUBECTL_VERBS = {"get", "wait", "create", "delete", "describe", "patch", "label", "annotate", "edit", "apply", "replace", "logs"}
# A stand-in for the cluster's API in the drill's dry run: it answers only reads ("get"), and resolves an unqualified
# Velero kind the way the cluster does, to CloudNativePG's backups (NotFound). Every call goes to calls.log, and every
# refused one also to rejected.log: the test reads both, so a refused call the drill swallows (|| true) still fails it.
FAKE_KUBECTL = r'''#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
VELERO = set(json.loads(%(kinds)r))
answers = json.loads(%(answers)r)
call = " ".join(args)
def log(name):
    with open(%(logs)r + "/" + name, "a") as f:
        f.write(call + "\n")
def refuse(message):
    log("rejected.log")
    sys.exit(message)
log("calls.log")
words = [a for i, a in enumerate(args) if not a.startswith("-") and not (i and args[i - 1] in ("-n", "--context", "-l", "-o"))]
verb, resource = (words + ["", ""])[:2]
if verb != "get":
    refuse("fake kubectl: the dry run must only read, not " + call)
if resource.split(".")[0] in VELERO and not resource.endswith(".velero.io"):
    refuse('Error from server (NotFound): backups.postgresql.cnpg.io "%%s" not found' %% (words[2:] or ["?"])[0])
for needles, output in answers:
    if all(n in call for n in needles):
        sys.stdout.write(output)
        sys.exit(0)
refuse("fake kubectl: unexpected call: " + call)
'''
FAKE_DOCKER = """#!/bin/sh
echo "docker $*" >> LOGS/calls.log
case "$1 $2" in
  "info --format") echo 29.0.0 ;;
  "network ls") ;;
  *) echo "docker $*" >> LOGS/rejected.log; echo "fake docker: the dry run must not run $*" >&2; exit 1 ;;
esac
"""
# The drill's download, predicate and verdict section ("# Why a download failed" up to the PROVEN summary), sourced
# with its tools stubbed: local_net prints the download script's lines from ROOT/results, sql and docker exec answer
# every predicate, and the wrong-generation hub stops at once, with its refusal unless REFUSES=0. ROOT/calls logs them.
DRILL_VERDICT_HARNESS = r"""set -euo pipefail
UUID_RE='^[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}$'
TENANT=TENANT_ID GENERATION=fixture ADMIN_TOKEN=fixture NODE_IMAGE=node HUB=hub PG=pg infrastructure=1
say() { printf '%s\n' "$*" >&2; }
fail() { say "FAILED: $*"; exit 1; }
inconclusive() { say "INCONCLUSIVE: $*"; exit 2; }
local_net() { cat ROOT/results; }
sql() { cat >/dev/null; echo sql >> ROOT/calls; echo 'pass|stub predicate|1'; }
work() { echo "work $*" >> ROOT/calls; }
start_hub() { echo "start_hub $*" >> ROOT/calls; }
running() { return 1; }
ready() { return 1; }
docker() {
  echo "docker $1" >> ROOT/calls
  case $1 in
    exec) cat >/dev/null; echo 1 ;;
    inspect) echo 1 ;;
    logs) if [ "$REFUSES" = 1 ]; then echo 'Recovery generation unavailable or unfenced'; fi ;;
  esac
}
source ROOT/segment.sh
echo "verdict: PROVEN"
"""


# A stand-in for the drill's networkless hub, in the same Node process tree as the download script, so it also runs
# under test-relay-rollout-backup.py's networkless node wrapper (on the container's loopback). It signs in with
# fixture-token and sets relay_session. Each archive's download answers ANSWERS[id] = {status, body (base64), cut}. A
# cut sends the headers and the body's start, then drops the connection. Then it runs download.mjs with its arguments
# and exits with its code.
FIXTURE_HUB = r"""import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
const [answersPath, script, ...args] = process.argv.slice(2);
const answers = JSON.parse(readFileSync(answersPath, 'utf8'));
const server = createServer((req, res) => {
  const reply = (status, body, headers = {}) => {
    res.writeHead(status, { 'content-length': body.length, ...headers });
    res.end(body);
  };
  if (req.method === 'POST') {
    let sent = '';
    req.on('data', c => (sent += c));
    req.on('end', () => req.url === '/api/auth/login' && JSON.parse(sent).token === 'fixture-token'
      ? reply(200, Buffer.from('{"ok":true}'), { 'set-cookie': 'relay_session=fixture; Path=/; HttpOnly' })
      : reply(401, Buffer.from('{"error":"Invalid sign-in token"}')));
    return;
  }
  if (req.headers.cookie !== 'relay_session=fixture') return reply(401, Buffer.from('{"error":"Sign in required"}'));
  // /api/clusters/agents/<worker>/archives/<id>/download
  const answer = answers[req.url.split('/')[6]] ?? { status: 404, body: Buffer.from('{"error":"Not found"}').toString('base64') };
  const body = Buffer.from(answer.body, 'base64');
  if (!answer.cut) return reply(answer.status, body);
  res.writeHead(answer.status, { 'content-length': body.length + 100000 });
  res.write(body, () => res.socket.destroy());
});
server.listen(0, '127.0.0.1', () => {
  const child = spawn(process.execPath, [script, ...args], {
    env: { ...process.env, RELAY_ADMIN_TOKEN: 'fixture-token', DRILL_HUB_URL: 'http://127.0.0.1:' + server.address().port },
    stdio: ['ignore', 'inherit', 'inherit'],
  });
  child.on('exit', code => process.exit(code ?? 1));
});
"""


def kubectl_resources(script):
    """(line number, resource) for every kubectl call (the drill's k helper, kubectl, $KUBECTL) with a verb."""
    found = []
    for number, line in enumerate(script.splitlines(), 1):
        words = line.replace("$(", " ").replace("(", " ").split()
        for i, word in enumerate(words):
            if word not in ("k", "kubectl", "$KUBECTL"):
                continue
            j = i + 1
            while j < len(words) and words[j].startswith("-"):
                j += 1 if "=" in words[j] else 2  # -n velero, --context admin@ai, --context=admin@ai
            if j + 1 < len(words) and words[j] in KUBECTL_VERBS and not words[j + 1].startswith("-"):
                for resource in words[j + 1].strip("'\"").split(","):
                    found.append((number, resource.split("/")[0]))
    return found


class DrillKubectlTest(unittest.TestCase):
    def test_every_velero_resource_the_drill_names_is_qualified(self):
        resources = kubectl_resources(DRILL.read_text())
        velero = [(n, r) for n, r in resources if r.split(".")[0].lower() in VELERO_KINDS]
        unqualified = [(n, r) for n, r in velero if not r.endswith(".velero.io")]
        self.assertEqual(unqualified, [], "name Velero kinds with their group, e.g. backups.velero.io")
        # The parser sees the drill's calls: the BackupStorageLocation (4), the Backup (2) and the PodVolumeBackups.
        self.assertEqual(sorted({r for _, r in velero}),
                         ["backups.velero.io", "backupstoragelocations.velero.io", "podvolumebackups.velero.io"])
        self.assertEqual(len(velero), 7)
        # And it flags the shape that broke: a bare kind after flags, inside a command substitution.
        self.assertEqual(kubectl_resources("""x=$(k -n velero get backup "$FROM_BACKUP" -o name)"""), [(1, "backup")])

    def test_the_drill_hub_runs_with_the_live_saved_work_flag(self):
        script = DRILL.read_text()
        # Relay registers the Saved work and download routes only with RELAY_INFRASTRUCTURE_INSTALLATIONS=1 (main.ts,
        # "if (workerRecovery)"). Without it every download was a 404 on 2026-12-15. The drill copies the live value.
        loop = script[script.index("live_env=()"):script.index("start_hub() {")]
        self.assertIn("for name in RELAY_INFRASTRUCTURE_INSTALLATIONS ", loop)
        start_hub = script[script.index("start_hub() {"):script.index("ready() {")]
        self.assertIn('${live_env[@]+"${live_env[@]}"}', start_hub)

    def test_the_download_script_tries_every_archive_and_keeps_each_status(self):
        root = Path(tempfile.mkdtemp(prefix="relay-drill-downloads-"))
        self.addCleanup(shutil.rmtree, root)
        tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
        good = gzip.compress(b"workspace " * 4096)
        archives, answers, sums = [], {}, []
        # (status, served body, recorded body, cut): a 404, a good archive, a wrong checksum, a transfer cut short after
        # the headers, and a body that matches SHA256SUMS but is not gzip. Then one archive of another tenant.
        cases = [(404, b'{"error":"Not found"}', good, False), (200, good, good, False), (200, good + b"x", good, False),
                 (200, good[:100], good, True), (200, b"not gzip", b"not gzip", False), (200, good, good, False)]
        for n, (status, served, recorded, cut) in enumerate(cases):
            storage = str(uuid.uuid4())
            row = {"tenant_id": other if n == 5 else tenant, "id": str(uuid.uuid4()), "worker_id": str(uuid.uuid4()),
                   "environment_id": str(uuid.uuid4()), "storage_id": storage, "file": f"archives/{storage}.tar.gz",
                   "sha256": hashlib.sha256(recorded).hexdigest(), "stream_bytes": str(len(b"workspace " * 4096)),
                   "stream_sha256": hashlib.sha256(b"workspace " * 4096).hexdigest()}
            if n == 1:
                row["environment_id"] = None  # an empty field mid-line must not shift the ones after it
            archives.append(row)
            answers[row["id"]] = {"status": status, "body": base64.b64encode(served).decode(), "cut": cut}
            sums.append(f"{row['sha256']}  {row['file']}")
        (root / "archives.json").write_text(json.dumps({"archives": archives}))
        (root / "SHA256SUMS").write_text("\n".join(sums) + "\n")
        (root / "answers.json").write_text(json.dumps(answers))
        (root / "hub.mjs").write_text(FIXTURE_HUB)
        script = DRILL.read_text()
        start = script.index("download.mjs\" <<'EOF'\n") + len("download.mjs\" <<'EOF'\n")
        (root / "download.mjs").write_text(script[start:script.index("\nEOF\n", start) + 1])
        # DUMP_ROOT tells test-relay-rollout-backup.py's node wrapper which directory to mount: ROOT.
        result = subprocess.run([NODE, *(str(root / f) for f in ("hub.mjs", "answers.json", "download.mjs", "archives.json",
                                                                 "SHA256SUMS")), tenant],
                                capture_output=True, text=True, timeout=60, env={**os.environ, "DUMP_ROOT": str(root / "dumps")})
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line.split("\x1f") for line in result.stdout.splitlines()]
        self.assertTrue(all(len(f) == 8 for f in lines), lines)
        self.assertEqual([(f[0], f[4], f[6]) for f in lines], [
            (archives[0]["id"], "404", "not downloaded"),
            (archives[1]["id"], "200", "ok"),
            (archives[2]["id"], "200", "differs from SHA256SUMS"),
            (archives[3]["id"], "200", "transfer failed"),
            (archives[4]["id"], "200", "verify failed"),
        ])
        self.assertEqual(lines[0][5:], ["21", "not downloaded", '{"error":"Not found"}'])
        self.assertEqual(lines[1][1:8], [archives[1]["worker_id"], "", archives[1]["storage_id"], "200", str(len(good)),
                                        "ok", ""])
        # The cut transfer keeps the hub's 200 and names the stage that failed, with the error.
        self.assertTrue(lines[3][7], lines[3])

    def run_download_verdict(self, rows, refuses=True):
        """The drill's own download, predicate and verdict section, with its tools stubbed: rows are what the
        download script printed. Returns (exit, stderr, calls)."""
        root = Path(tempfile.mkdtemp(prefix="relay-drill-verdict-"))
        self.addCleanup(shutil.rmtree, root)
        script = DRILL.read_text()
        (root / "segment.sh").write_text(script[script.index("# Why a download failed"):script.index("cat <<EOF\nPROVEN")])
        (root / "results").write_text("".join("\x1f".join(r) + "\n" for r in rows))
        harness = root / "harness.sh"
        harness.write_text(DRILL_VERDICT_HARNESS.replace("ROOT", str(root)).replace("TENANT_ID", str(uuid.uuid4())))
        result = subprocess.run(["bash", str(harness)], capture_output=True, text=True, timeout=60,
                                env={**os.environ, "REFUSES": "1" if refuses else "0"})
        calls = (root / "calls").read_text().splitlines() if (root / "calls").exists() else []
        return result, calls

    @staticmethod
    def download_row(status, verdict, body=""):
        """One line of download.mjs, as a list: id, worker, environment, storage, status, bytes, verdict, body."""
        return [str(uuid.uuid4()) for _ in range(4)] + [status, "21", verdict, body]

    def test_every_failed_download_gets_its_predicates_and_the_fence_check_runs_before_the_verdict(self):
        rows = [self.download_row("404", "not downloaded", '{"error":"Not found"}'), self.download_row("200", "ok"),
                self.download_row("200", "differs from SHA256SUMS")]
        result, calls = self.run_download_verdict(rows)
        self.assertEqual(result.returncode, 1, result.stderr)
        err = result.stderr
        # Both failures are explained, the 200 that failed verification too, and the archive after the first failure
        # was still counted.
        self.assertEqual(err.count("route registered"), 2, err)
        self.assertEqual(err.count("[pass] stub predicate: 1"), 2, err)
        self.assertIn(f"Download {rows[1][0]}: HTTP 200, 21 bytes; matches SHA256SUMS and stream_sha256", err)
        self.assertIn(f"Download {rows[2][0]}: HTTP 200, 21 bytes; differs from SHA256SUMS", err)
        # The wrong-generation check ran before the verdict, and the verdict names the failures.
        self.assertIn("start_hub hub-wrong /work/hub/run/wrong-generation.json", calls)
        refused = err.index("A start with a wrong generation is refused")
        self.assertLess(refused, err.index("FAILED: 2 of 3 Saved work downloads failed (predicates above)"))
        self.assertNotIn("verdict: PROVEN", result.stdout)

    def test_a_download_failure_outranks_an_inconclusive_fence_check_and_all_ok_is_proven(self):
        result, _ = self.run_download_verdict([self.download_row("0", "request failed", "fetch failed")], refuses=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("FAILED: 1 of 1 Saved work downloads failed (predicates above); and the wrong-generation check was "
                      "inconclusive: the hub with a wrong generation stopped (exit 1) without its refusal", result.stderr)
        self.assertNotIn("INCONCLUSIVE:", result.stderr)
        result, _ = self.run_download_verdict([self.download_row("200", "ok")], refuses=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("INCONCLUSIVE: the hub with a wrong generation stopped (exit 1) without its refusal", result.stderr)
        no_environment = self.download_row("200", "ok")
        no_environment[2] = ""
        result, _ = self.run_download_verdict([self.download_row("200", "ok"), no_environment])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 of 2 downloads match SHA256SUMS and stream_sha256", result.stderr)
        self.assertIn("verdict: PROVEN", result.stdout)
        self.assertNotIn("route registered", result.stderr)

    def dry_run(self, drill):
        root = Path(tempfile.mkdtemp(prefix="relay-drill-"))
        self.addCleanup(shutil.rmtree, root)
        pod = next(d for d in DOCS if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        node = next(c for c in pod["containers"] if c["name"] == "archives")["image"]
        postgres = next(c for c in pod["initContainers"] if c["name"] == "database")["image"]
        policy = next(d for d in yaml.safe_load_all((REPO / "kubernetes/apps/backup/velero/volume-policy.yaml").read_text())
                      if d["metadata"]["name"] == "velero-volume-policy")["data"]["volume-policy.yaml"]
        answers = [
            (["cronjob relay-postgres-dump", "containers[*].name"], "archives"),
            (["cronjob relay-postgres-dump", 'containers[?(@.name=="archives")].image'], node),
            (["cronjob relay-postgres-dump", 'initContainers[?(@.name=="database")].image'], postgres),
            (["deploy relay", 'containers[?(@.name=="relay")].image'], "registry.example/relay/control-plane@sha256:" + "0" * 64),
            (["pvc relay-archive-backup", "velero-skip"], "weekly"),
            (["pvc relay-agent-archives", "velero-skip"], "always"),
            (["configmap velero-volume-policy", "volume-policy"], policy),
            (["backupstoragelocations.velero.io default", "s3Url"], "https://192.0.2.10:7070"),
            (["backupstoragelocations.velero.io default", "bucket"], "velero"),
            (["backupstoragelocations.velero.io default", "region"], "us-east-1"),
            (["backupstoragelocations.velero.io default", "prefix"], ""),
            (["backups.velero.io velero-daily-20261215020041", "phase"], "Completed"),
        ]
        bin_dir, logs = root / "bin", root / "logs"
        bin_dir.mkdir()
        logs.mkdir()
        kubectl, docker = bin_dir / "kubectl", bin_dir / "docker"
        kubectl.write_text(FAKE_KUBECTL % {"kinds": json.dumps(sorted(VELERO_KINDS)), "answers": json.dumps(answers),
                                           "logs": str(logs)})
        docker.write_text(FAKE_DOCKER.replace("LOGS", str(logs)))
        for tool in (kubectl, docker):
            tool.chmod(0o755)
        result = subprocess.run(["bash", str(drill), "--from-backup", "velero-daily-20261215020041"], capture_output=True,
                                text=True, timeout=60, env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                                                            "KUBECTL": str(kubectl)})
        read = lambda name: (logs / name).read_text().splitlines() if (logs / name).exists() else []
        return result, read("calls.log"), read("rejected.log")

    def test_the_from_backup_dry_run_preflight_passes_against_an_api_that_rejects_bare_velero_kinds(self):
        result, calls, rejected = self.dry_run(DRILL)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Every call was a read the fake API answered: none was refused, even one the drill might swallow.
        self.assertEqual(rejected, [])
        kubectl_calls = [c for c in calls if not c.startswith("docker ")]
        self.assertEqual(len(kubectl_calls), 12, calls)
        self.assertTrue(all(c.split()[2] == "get" for c in kubectl_calls), calls)
        self.assertIn("DRY RUN: nothing was changed", result.stdout)
        self.assertIn("(skipped: --from-backup velero-daily-20261215020041)", result.stdout)
        self.assertIn("repository s3://velero/kopia/relay/ at 192.0.2.10:7070", result.stderr)

    def test_the_fake_api_reproduces_the_bare_backup_refusal(self):
        root = Path(tempfile.mkdtemp(prefix="relay-drill-bare-"))
        self.addCleanup(shutil.rmtree, root)
        bare = root / "drill.sh"
        bare.write_text(DRILL.read_text().replace('get backups.velero.io "$FROM_BACKUP"', 'get backup "$FROM_BACKUP"'))
        result, _, rejected = self.dry_run(bare)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn('backups.postgresql.cnpg.io "velero-daily-20261215020041" not found', result.stderr)
        self.assertIn("REFUSED: backup velero-daily-20261215020041 is not Completed", result.stderr)
        self.assertEqual(rejected, ["-n velero get backup velero-daily-20261215020041 -o jsonpath={.status.phase}"])


if __name__ == "__main__":
    unittest.main()
