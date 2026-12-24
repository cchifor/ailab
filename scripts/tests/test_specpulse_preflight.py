"""scripts/specpulse-preflight/nul_count.py and p4_over_limit.py: the read-only counts an operator runs on a backup copy.

Every database here is synthetic and is built in a temporary directory. The scripts run as the operator runs them, as
their own process; a few cases load them by path to stop a run at an exact point. Stored values carry the word CANARY,
which must never be printed.
"""
import contextlib
import importlib.util
import io
import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
import zlib
from unittest import mock

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "specpulse-preflight"
NUL_SCRIPT = SCRIPTS / "nul_count.py"
P4_SCRIPT = SCRIPTS / "p4_over_limit.py"


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nul = load(NUL_SCRIPT)
p4 = load(P4_SCRIPT)


def z(text):
    return zlib.compress(text.encode())


RUNS = """
CREATE TABLE runs(id INTEGER PRIMARY KEY, status TEXT, trigger TEXT, code_snapshot_id INTEGER);
CREATE TABLE code_snapshots(id INTEGER PRIMARY KEY, chunk_key TEXT);
CREATE TABLE snapshot_files(snapshot_id INTEGER, path TEXT, blob_sha TEXT);
CREATE TABLE file_index(chunk_key TEXT, blob_sha TEXT, path TEXT, norm_hash TEXT);
CREATE TABLE file_chunks(chunk_key TEXT, blob_sha TEXT, path TEXT, symbol TEXT, content_hash TEXT);
CREATE TABLE chunk_store(id INTEGER PRIMARY KEY, content_hash TEXT, text_z BLOB);
CREATE TABLE chunk_terms(search_version TEXT, content_hash TEXT, terms_z BLOB, PRIMARY KEY(search_version, content_hash)) WITHOUT ROWID;
CREATE TABLE test_source_files(norm_hash TEXT PRIMARY KEY, text_z BLOB) WITHOUT ROWID;
CREATE TABLE quality_file_facts(profile TEXT, chunk_key TEXT, blob_sha TEXT, path TEXT, facts BLOB,
    PRIMARY KEY(profile, chunk_key, blob_sha, path)) WITHOUT ROWID;
CREATE TABLE validation_revisions(run_id INTEGER PRIMARY KEY, base_run INTEGER, snapshot BLOB, delta TEXT);
CREATE TABLE agent_calls(id INTEGER PRIMARY KEY, stop_reason TEXT, request_z BLOB, response_z BLOB);
CREATE TABLE run_test_inventory(run_id INTEGER PRIMARY KEY, inventory_key TEXT);
CREATE TABLE run_logs(run_id INTEGER, message TEXT);
CREATE TABLE settings(class TEXT, json TEXT);
"""


class Case(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = pathlib.Path(temporary.name)
        self.db = self.folder / "copy.db"

    def build(self, script, rows=()):
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as conn:
            conn.executescript(script)
            conn.execute("BEGIN")
            for sql, parameters in rows:
                conn.execute(sql, parameters)
            conn.execute("COMMIT")

    def run_script(self, script, *args, path=None):
        done = subprocess.run([sys.executable, "-I", str(script), *args, str(path or self.db)],
                              capture_output=True, timeout=120)
        return done.returncode, done.stdout.decode(), done.stderr.decode()

    def counted(self, script, *args, stdin=False):
        """A run that must not change the file, add a file beside it, write to stderr or show a stored value."""
        before = self.db.read_bytes()
        code, out, err = self.run_script(script, *args, "--at-rest")
        self.assertEqual(err, "")
        self.assertNotIn("CANARY", out)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual([p.name for p in self.folder.iterdir()], [self.db.name])
        return code, out

    def patched(self, script, patch, *args):
        """The script as __main__, after `patch` has changed sqlite3 in that process."""
        program = (f"import os, runpy, signal, sqlite3, sys\n{patch}\n"
                   f"sys.argv = [sys.argv[1], *{list(args)!r}, '--at-rest', sys.argv[2]]\n"
                   "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        done = subprocess.run([sys.executable, "-I", "-c", program, str(script), str(self.db)],
                              capture_output=True, text=True, timeout=120)
        return done.returncode, done.stdout, done.stderr


class BothScripts(Case):
    SCRIPTS = (NUL_SCRIPT, P4_SCRIPT)
    PARTIAL = "PARTIAL: the run ended on an error; any counts above are not complete\n"

    def test_a_missing_file(self):
        for script in self.SCRIPTS:
            self.assertEqual(self.run_script(script), (2, "error: no such file\n", ""))
            self.assertFalse(self.db.exists())

    def test_a_file_that_is_not_a_database(self):
        self.db.write_text("CANARY is no database " * 100)
        for script in self.SCRIPTS:
            self.assertEqual(self.counted(script), (2, "error: DatabaseError SQLITE_NOTADB\n" + self.PARTIAL))

    def test_an_empty_file_and_a_wrong_database_never_look_clean(self):
        expected = (2, "error: none of the expected tables is in this file\n")
        self.db.write_bytes(b"")
        for script in self.SCRIPTS:
            self.assertEqual(self.counted(script), expected)
        self.build("CREATE TABLE other(a TEXT); INSERT INTO other VALUES('CANARY');")
        for script in self.SCRIPTS:
            self.assertEqual(self.counted(script), expected)

    def test_a_copy_with_a_wal_beside_it_is_refused(self):
        self.build("CREATE TABLE users(username TEXT);")
        (self.folder / "copy.db-wal").write_bytes(b"")
        for script in self.SCRIPTS:
            code, out, _ = self.run_script(script, "--at-rest")
            self.assertEqual(code, 2)
            self.assertIn("--at-rest is for a copy", out)

    def test_the_connection_cannot_write(self):
        self.build("CREATE TABLE users(username TEXT);")
        before = self.db.read_bytes()
        for module in (nul, p4):
            with contextlib.closing(module.open_database(self.db, True)) as conn:
                for sql in ("INSERT INTO users VALUES('a')", "UPDATE users SET username=1", "DELETE FROM users",
                            "DROP TABLE users", "CREATE TABLE y(a)", "CREATE TEMP TABLE y(a)", "ATTACH ':memory:' AS z",
                            "PRAGMA query_only=OFF", "PRAGMA journal_mode=WAL", "BEGIN IMMEDIATE", "VACUUM"):
                    with self.assertRaises(sqlite3.DatabaseError, msg=sql):
                        conn.execute(sql)
        self.assertEqual(self.db.read_bytes(), before)

    def test_a_signal_ends_with_exit_2(self):
        self.build("CREATE TABLE users(username TEXT);")
        for name in ("SIGTERM", "SIGINT"):
            patch = ("real = sqlite3.connect\n"
                     f"def connect(*a, **k):\n    os.kill(os.getpid(), signal.{name})\n    return real(*a, **k)\n"
                     "sqlite3.connect = connect")
            for script in self.SCRIPTS:
                self.assertEqual(self.patched(script, patch),
                                 (2, self.PARTIAL, "error: stopped before the end; any counts above are partial\n"))

    def test_an_unexpected_error_shows_its_type_only(self):
        self.build("CREATE TABLE users(username TEXT);")
        for kind, expected in (("RuntimeError", "error: RuntimeError\n"),
                               ("KeyboardInterrupt", "error: stopped before the end; any counts above are partial\n")):
            patch = f"def connect(*a, **k):\n    raise {kind}('CANARY')\nsqlite3.connect = connect"
            for script in self.SCRIPTS:
                self.assertEqual(self.patched(script, patch), (2, self.PARTIAL, expected))

    # Each script with a count it prints before the statement that fails: a finding in a text table, then the
    # compressed column; the limits of the table before, then the next table.
    BEFORE = ((NUL_SCRIPT, ("--chunks",), "chunk_signals.value: rows=1 "), (P4_SCRIPT, (), "ci_case_names|name|1200|0\n"))
    ROWS = [("INSERT INTO chunk_signals VALUES(?, 'p')", ("a\0b",))]

    def test_counts_before_an_error_of_sqlite_are_labelled_partial(self):
        # The compressed table lacks a column the count names; the view fails when a row of it is read (integer overflow).
        self.build("CREATE TABLE chunk_signals(value TEXT, path TEXT);"
                   "CREATE TABLE chunk_store(id INTEGER PRIMARY KEY, other TEXT, text_z BLOB);"
                   "CREATE TABLE ci_case_names(classname TEXT, name TEXT);"
                   "CREATE VIEW ci_report_entries AS SELECT CAST(abs(-9223372036854775807 - 1) AS TEXT) AS path;", self.ROWS)
        nul_case, _ = self.BEFORE
        script, args, counted = nul_case
        code, out, err = self.run_script(script, *args, "--at-rest")
        self.assertEqual((code, err), (2, ""), out)
        self.assertIn(counted, out)
        self.assertTrue(out.endswith("error: OperationalError SQLITE_ERROR\n" + self.PARTIAL), out)
        self.assertNotIn("summary:", out)
        # The size count goes on: the failing table is named, and the run is still not a finished one.
        code, out, err = self.run_script(P4_SCRIPT, "--at-rest")
        self.assertEqual((code, err), (2, ""), out)
        self.assertIn("ci_report_entries (failed: OperationalError SQLITE_ERROR)", out)
        self.assertIn("ci_case_names|name|1200|0\n", out)
        self.assertIn("PARTIAL: the counts above are not complete\nsummary: ", out)

    def test_counts_before_an_unexpected_error_are_labelled_partial(self):
        self.build("CREATE TABLE chunk_signals(value TEXT, path TEXT);"
                   "CREATE TABLE chunk_store(id INTEGER PRIMARY KEY, content_hash TEXT, text_z BLOB);"
                   "CREATE TABLE ci_case_names(classname TEXT, name TEXT); CREATE TABLE ci_report_entries(path TEXT);", self.ROWS)
        patch = ("real = sqlite3.connect\n"
                 "class Proxy:\n"
                 "    def __init__(self, conn):\n        object.__setattr__(self, 'conn', conn)\n"
                 "    def __getattr__(self, name):\n        return getattr(self.conn, name)\n"
                 "    def __setattr__(self, name, value):\n        setattr(self.conn, name, value)\n"
                 "    def execute(self, sql, *rest):\n"
                 "        if sql.startswith('SELECT') and ('FROM ci_report_entries' in sql or 'FROM chunk_store' in sql):\n"
                 "            raise RuntimeError('CANARY')\n"
                 "        return self.conn.execute(sql, *rest)\n"
                 "sqlite3.connect = lambda *a, **k: Proxy(real(*a, **k))")
        for script, args, counted in self.BEFORE:
            code, out, err = self.patched(script, patch, *args)
            self.assertEqual((code, err), (2, "error: RuntimeError\n"), out)
            self.assertIn(counted, out)
            self.assertTrue(out.endswith(self.PARTIAL), out)
            self.assertNotIn("summary:", out)
            self.assertNotIn("CANARY", out + err)


class NulCount(Case):
    SCHEMA = """
    CREATE TABLE test_declarations(title TEXT, suite TEXT, tags TEXT, position INTEGER);
    CREATE TABLE test_judgments(note TEXT);
    CREATE TABLE chunk_signals(value VARCHAR(9));
    CREATE TABLE untyped(a, "odd ""name" TEXT);
    CREATE TABLE requirements(text TEXT);
    CREATE TABLE clean(a TEXT, b BLOB);
    CREATE TABLE chunk_store(id INTEGER PRIMARY KEY, content_hash TEXT, text_z BLOB);
    CREATE VIRTUAL TABLE chunk_fts USING fts5(text, content='');
    CREATE VIEW seen AS SELECT note FROM test_judgments;
    """

    def clean_rows(self):
        slash = json.dumps(["CANARY plain \\u0000 text"])  # an escaped backslash: not a finding
        return [("INSERT INTO clean VALUES('CANARY', ?)", (b"a\0b",)),
                ("INSERT INTO test_declarations VALUES('CANARY', ?, '[]', 1)", (slash,)),
                ("INSERT INTO requirements VALUES('[x] CANARY prose about \\u0000')", ()),  # begins with [, not JSON
                ("INSERT INTO chunk_store(content_hash, text_z) VALUES('h', ?)", (z("CANARY good"),))]

    def test_a_clean_database(self):
        self.build(self.SCHEMA, self.clean_rows())
        code, out = self.counted(NUL_SCRIPT, "--compressed")
        self.assertEqual(code, 0, out)
        self.assertIn("summary: findings=0 tables_read=7 not_finished=0 expected_tables=5/", out)
        self.assertNotIn("PARTIAL", out)

    def test_each_kind_of_finding(self):
        slash = json.dumps(["plain \\u0000 text"])
        three = [("CANARY\0b", json.dumps(["CANARY\0"]), json.dumps(["CANARY\\\0"])), ("CANARY\0", slash, "[]"),
                 ("\0", "[]", "[]")]
        rows = self.clean_rows() + [("INSERT INTO test_declarations VALUES(?,?,?,1)", row) for row in three] + [
            ("INSERT INTO test_judgments VALUES('CANARY' || char(0))", ()),
            ("INSERT INTO chunk_signals VALUES(?)", ("CANARY\0",)),
            ("INSERT INTO untyped VALUES(?, ?)", (json.dumps({"CANARY": "\0"}), "\0\\u0000")),
            ("INSERT INTO untyped VALUES(?, 'x')", (b"bytes\0",)),
            ("INSERT INTO chunk_store(content_hash, text_z) VALUES('i', ?)", (z("CANARY\0"),))]
        self.build(self.SCHEMA, rows)
        code, out = self.counted(NUL_SCRIPT, "--chunks")
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines()[:8], [
            "chunk_signals.value: rows=1 raw=1 escape=0 | not split",
            "test_declarations.title: rows=4 raw=3 escape=0 | not split",
            "test_declarations.suite: rows=4 raw=0 escape=1 | not split",
            "test_declarations.tags: rows=4 raw=0 escape=1 | not split",
            "test_judgments.note: rows=1 raw=1 escape=0 | not split",
            "untyped.a: rows=2 raw=0 escape=1 (guessed) | not split",
            'untyped.odd "name: rows=2 raw=1 escape=0 | not split',
            "chunk_store.text_z: rows=2 raw=1 not_decompressed=0 | not split",
        ])
        self.assertIn("summary: findings=8 ", out)
        for left in ("chunk_fts (virtual table)", "chunk_fts_data (shadow", "seen (view)"):
            self.assertIn(left, out)

    def runs_database(self, *, runs=True):
        """Run 2 is the newest successful analysis run: run 3 failed, run 4 is a validation."""
        word = json.dumps({"CANARY\0": 1})
        note = json.dumps([["CANARY\0"]], ensure_ascii=False)
        spelled = json.dumps(["CANARY spells \\u0000"])
        many = [
            ("runs VALUES(?,?,?,?)", [(1, "succeeded", "manual", 1), (2, "succeeded_with_warnings", "schedule", 2),
                                      (3, "failed:other", "manual", 2), (4, "succeeded", "validation", None)] if runs else []),
            ("code_snapshots VALUES(?,?)", [(1, "k1"), (2, "k2")]),
            ("snapshot_files VALUES(?,?,?)", [(1, "a.ts", "old"), (2, "a.ts", "new")]),
            ("file_index VALUES(?,?,?,?)", [("k1", "old", "a.ts", "n-old"), ("k2", "new", "a.ts", "n-new")]),
            ("file_chunks VALUES(?,?,'a.ts',?,?)", [("k1", "old", "CANARY\0", "h-old"), ("k2", "new", "CANARY\0", "h-new"),
                                                   ("k2", "gone", "CANARY\0", "h-gone")]),
            ("chunk_store(content_hash,text_z) VALUES(?,?)", [("h-old", z("a\0")), ("h-new", z("b\0")),
                                                             ("h-new", z("clean")), ("h-gone", z("c\0"))]),
            ("chunk_terms VALUES(?,?,?)", [("1", "h-old", z(word)), ("2", "h-old", z(word)), ("2", "h-new", z("{}"))]),
            ("test_source_files VALUES(?,?)", [("n-old", z("x")), ("n-new", z("y\0")), ("n-odd", b"not zlib")]),
            ("quality_file_facts VALUES('p',?,?,'a.ts',?)", [("k1", "old", z(word)), ("k2", "new", z(word))]),
            ("validation_revisions VALUES(?,?,?,'{}')", [(5, 1, z(note)), (6, 2, z(note)), (7, 2, z(spelled))]),
            ("agent_calls(stop_reason,request_z,response_z) VALUES(?,?,?)", [
                ("end", z(spelled), z(json.dumps({"CANARY": "q\0"}))), ("CANARY\0", None, None),
                ("end", z(json.dumps({"m": "\0"})), z("CANARY \0 text"))]),
            ("run_test_inventory VALUES(?,?)", [(2, "i2")]),
            ("run_logs VALUES(?,?)", [(1, "CANARY\0"), (1, "CANARY\0"), (2, "CANARY\0"), (3, "CANARY\0")]),
            ("settings VALUES('sources',?)", [(json.dumps({"n": "\0"}),)]),
        ]
        self.build(RUNS, [(f"INSERT INTO {sql}", row) for sql, rows in many for row in rows])

    def test_the_split_and_every_compressed_column(self):
        self.runs_database()
        code, out = self.counted(NUL_SCRIPT, "--compressed")
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines()[:-3], [
            "agent_calls.stop_reason: rows=3 raw=1 escape=0 | not split",
            "file_chunks.symbol: rows=3 raw=3 escape=0 | current raw=1 escape=0 | history raw=2 escape=0",
            "run_logs.message: rows=4 raw=4 escape=0 | current raw=1 escape=0 | history raw=3 escape=0",
            "settings.json: rows=1 raw=0 escape=1 | current raw=0 escape=1 | history raw=0 escape=0",
            "chunk_store.text_z: rows=4 raw=3 not_decompressed=0 | current raw=1 | history raw=2",
            "test_source_files.text_z: rows=3 raw=1 not_decompressed=1 | current raw=1 | history raw=0",
            "chunk_terms.terms_z: rows=3 escape=2 not_decompressed=0 | current escape=0 | history escape=2",
            "quality_file_facts.facts: rows=2 escape=2 not_decompressed=0 | current escape=1 | history escape=1",
            "validation_revisions.snapshot: rows=3 escape=2 not_decompressed=0 | current escape=1 | history escape=1",
            "agent_calls.request_z: rows=2 escape=1 not_decompressed=0 | not split",
            "agent_calls.response_z: rows=2 raw=1 escape=1 not_decompressed=0 | not split",
        ])
        self.assertIn("compressed=all successful_run=2 validation_base_run=none ", out)
        only = self.counted(NUL_SCRIPT, "--chunks")[1]
        self.assertIn("chunk_store.text_z", only)
        self.assertNotIn("response_z", only)
        plain = self.counted(NUL_SCRIPT)[1]
        self.assertNotIn("_z:", plain)
        self.assertIn("compressed=none", plain)

    def test_no_successful_run(self):
        self.runs_database(runs=False)
        out = self.counted(NUL_SCRIPT, "--compressed")[1]
        self.assertNotIn("current", out)
        self.assertEqual(out.count("| not split"), 11)
        self.assertIn("successful_run=none validation_base_run=none ", out)

    def summaries(self, *rows):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE run_validation_summary(run_id INTEGER PRIMARY KEY, counts_json TEXT)")
            conn.executemany("INSERT INTO run_validation_summary VALUES(?, '{}')", [(run,) for run in rows])

    def test_current_covers_the_validation_base_run_too(self):
        """Run 5 is partial and has a validation summary: what it refers to is current as well as what run 2 does."""
        self.runs_database()
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO runs VALUES(5, 'partial', 'manual', 1)")
            conn.execute("INSERT INTO run_logs VALUES(5, 'CANARY' || char(0))")
        self.summaries(1, 5)
        code, out = self.counted(NUL_SCRIPT, "--compressed")
        self.assertEqual(code, 1, out)
        self.assertIn("successful_run=2 validation_base_run=5 ", out)
        for line in ("run_logs.message: rows=5 raw=5 escape=0 | current raw=2 escape=0 | history raw=3 escape=0",
                     "file_chunks.symbol: rows=3 raw=3 escape=0 | current raw=2 escape=0 | history raw=1 escape=0",
                     "chunk_store.text_z: rows=4 raw=3 not_decompressed=0 | current raw=2 | history raw=1",
                     "test_source_files.text_z: rows=3 raw=1 not_decompressed=1 | current raw=1 | history raw=0",
                     "quality_file_facts.facts: rows=2 escape=2 not_decompressed=0 | current escape=2 | history escape=0",
                     "validation_revisions.snapshot: rows=3 escape=2 not_decompressed=0 | current escape=1 | history escape=1"):
            self.assertIn(line, out.splitlines())

    def test_the_validation_base_run_without_a_successful_run(self):
        self.build(RUNS, [("INSERT INTO runs VALUES(1, 'partial', 'manual', 1)", ()),
                          ("INSERT INTO run_logs VALUES(1, 'CANARY' || char(0))", ())])
        self.summaries(1)
        out = self.counted(NUL_SCRIPT)[1]
        self.assertIn("run_logs.message: rows=1 raw=1 escape=0 | current raw=1 escape=0 | history raw=0 escape=0", out)
        self.assertIn("successful_run=none validation_base_run=1 ", out)

    def test_a_run_without_a_trigger_is_an_analysis_run(self):
        self.build(RUNS, [("INSERT INTO runs VALUES(7, 'succeeded', NULL, 1)", ()),
                          ("INSERT INTO run_logs VALUES(7, 'CANARY' || char(0))", ())])
        self.summaries(7)
        self.assertIn("successful_run=7 validation_base_run=7 ", self.counted(NUL_SCRIPT)[1])

    def test_text_in_a_column_of_any_declared_type_is_counted(self):
        self.build("CREATE TABLE settings(n INTEGER, r REAL, b BLOB, d DATETIME, json TEXT);",
                   [("INSERT INTO settings VALUES(?,?,?,?,'{}')", ("CANARY\0",) * 4),
                    ("INSERT INTO settings VALUES(1, 1.5, ?, 2, '{}')", (b"CANARY\0",))])
        code, out = self.counted(NUL_SCRIPT)
        self.assertEqual(code, 1, out)
        for column in "nrbd":
            self.assertIn(f"settings.{column}: rows=2 raw=1 escape=0 |", out)

    def test_a_split_that_does_not_compile_is_named(self):
        """A column of the split renamed: seen without a finding, and said apart from "not split" with one."""
        self.runs_database()
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("ALTER TABLE run_logs RENAME COLUMN run_id TO run")
        out = self.counted(NUL_SCRIPT, "--compressed")[1]
        self.assertIn("run_logs.message: rows=4 raw=4 escape=0 | split failed", out)
        line = next(line for line in out.splitlines() if line.startswith("split_statements="))
        self.assertRegex(line, r"^split_statements=(\d+)/(\d+) compiled; not compiled: .*\brun_logs\b")
        clean = self.folder / "clean"
        clean.mkdir()
        self.folder, self.db = clean, clean / "copy.db"
        self.build("CREATE TABLE run_logs(run INTEGER, message TEXT); CREATE TABLE snapshot_files(snapshot_id INTEGER);"
                   "CREATE TABLE chunk_store(content_hash TEXT);")
        code, out = self.counted(NUL_SCRIPT)
        self.assertEqual(code, 0, out)
        self.assertIn("split_statements=1/3 compiled; not compiled: run_logs, chunk_store (referred)", out)

    def test_a_referred_statement_that_fails_is_named(self):
        self.runs_database()
        with mock.patch.dict(nul.REFERRED, {"chunk_store": "SELECT missing FROM snapshot_files"}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(nul.main(["--compressed", "--at-rest", str(self.db)]), 1)
        self.assertIn("chunk_store.text_z: rows=4 raw=3 not_decompressed=0 | split failed", out.getvalue())
        self.assertIn("not compiled: chunk_store (referred)", out.getvalue())

    def test_batches_reach_every_row(self):
        self.runs_database()
        whole = self.counted(NUL_SCRIPT, "--compressed")[1].splitlines()[:-1]
        small = tuple((*part[:-1], 1) for part in nul.COMPRESSED)
        out = io.StringIO()
        with mock.patch.object(nul, "COMPRESSED", small), contextlib.redirect_stdout(out):
            self.assertEqual(nul.main(["--compressed", str(self.db)]), 1)
        self.assertEqual(out.getvalue().splitlines()[:-1], whole)

    def test_the_time_limit(self):
        self.build(self.SCHEMA, self.clean_rows())
        code, out = self.counted(NUL_SCRIPT, "--chunks", "--limit-seconds", "0")
        self.assertEqual(code, 2, out)
        self.assertIn("NOT FINISHED (time limit): chunk_signals, chunk_store,", out)
        self.assertIn("PARTIAL", out)
        self.assertIn("expected_tables=0/", out)

    def test_an_unfinished_run_with_findings_exits_2(self):
        self.build(self.SCHEMA, self.clean_rows() + [("INSERT INTO chunk_signals VALUES(?)", ("CANARY\0",))])
        real = nul.Report.table

        def then_late(report, *args):
            real(report, *args)
            report.ends = 0

        out = io.StringIO()
        with mock.patch.object(nul.Report, "table", then_late), contextlib.redirect_stdout(out):
            self.assertEqual(nul.main(["--at-rest", str(self.db)]), 2)
        self.assertIn("chunk_signals.value: rows=1 raw=1 escape=0", out.getvalue())
        self.assertIn("PARTIAL: the counts above are not complete", out.getvalue())
        self.assertIn("summary: findings=1 tables_read=1 ", out.getvalue())

    def test_an_unfinished_split_exits_2(self):
        self.runs_database()
        real = nul.Report.split

        def late_split(report, *args):
            report.unfinished.append("run_logs (split)")
            return real(report, *args)

        with mock.patch.object(nul.Report, "split", late_split), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(nul.main(["--at-rest", str(self.db)]), 2)

    def test_a_long_statement_is_interrupted(self):
        self.build(self.SCHEMA, [("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<2000000)"
                                  " INSERT INTO clean SELECT 'CANARY ' || i, NULL FROM n", ())])
        code, out = self.counted(NUL_SCRIPT, "--limit-seconds", "0.2")
        self.assertEqual(code, 2, out)
        self.assertIn("clean", out.split("NOT FINISHED")[1])

    def bytes_run(self, *args):
        """A finished run on a database with text that is not UTF-8: none of those bytes on either stream."""
        before = self.db.read_bytes()
        done = subprocess.run([sys.executable, "-I", str(NUL_SCRIPT), *args, "--at-rest", str(self.db)],
                              capture_output=True, timeout=120)
        self.assertEqual(done.stderr, b"")
        for stored in (b"CANARY", b"\xff", b"\xfe"):
            self.assertNotIn(stored, done.stdout)
        self.assertEqual(self.db.read_bytes(), before)
        return done.returncode, done.stdout.decode()

    def test_keys_and_paths_that_are_not_utf8_are_paged_past(self):
        """Every key is bad, so the last key of each batch is. 1,050 rows are 3 to 11 batches."""
        count, later = 1050, 900

        def bad(kind, i):
            return b"CANARY-\xff\xfe-" + f"{kind}{i:05d}".encode()

        word, plain = z(json.dumps({"a\0": 1})), z("{}")
        t = "CAST(? AS TEXT)"
        rows = []
        for i in range(count):
            hit = i in (0, later)
            rows += [
                (f"INSERT INTO quality_file_facts VALUES('p','k',{t},{t},?)",
                 (bad("b", i), bad("p", i), word if hit else plain)),
                (f"INSERT INTO test_source_files VALUES({t},?)", (bad("n", i), z("y\0" if hit else "y"))),
                (f"INSERT INTO chunk_terms VALUES({t},{t},?)", (bad("v", i), bad("h", i), word if hit else plain)),
                (f"INSERT INTO chunk_store(content_hash,text_z) VALUES({t},?)", (bad("h", i), z("y\0" if hit else "y"))),
                (f"INSERT INTO run_logs VALUES(1,{t})", (bad("m", i) + (b"\0" if hit else b""),)),
            ]
        self.build(RUNS, rows)
        code, out = self.bytes_run("--compressed")
        self.assertEqual(code, 1, out)
        self.assertEqual(out.splitlines()[:-3], [
            "run_logs.message: rows=1050 raw=2 escape=0 | not split",
            "chunk_store.text_z: rows=1050 raw=2 not_decompressed=0 | not split",
            "test_source_files.text_z: rows=1050 raw=2 not_decompressed=0 | not split",
            "chunk_terms.terms_z: rows=1050 escape=2 not_decompressed=0 | not split",
            "quality_file_facts.facts: rows=1050 escape=2 not_decompressed=0 | not split",
        ])
        self.assertIn("not_finished=0 ", out)

    def test_a_text_key_is_paged_by_all_of_its_columns(self):
        """One column only would read the table again for every batch."""
        self.build(RUNS)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            for table, column, key, naming, _, size in nul.COMPRESSED:
                after = tuple(1 if name in ("id", "run_id") else "a" for name in key)
                sql, parameters = nul._bind(
                    f"SELECT {column},{','.join((*key, *naming))} FROM {table} WHERE ({','.join(key)})"
                    f">({','.join('?' * len(key))}) ORDER BY {','.join(key)} LIMIT {size}", after)
                plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, parameters))
                self.assertNotIn("TEMP B-TREE", plan)
                searched = "rowid" if len(key) == 1 and key[0] in ("id", "run_id") else ",".join(key)
                self.assertIn(f"({searched}>?)" if len(key) == 1 else f"(({searched})>(", plan, table)

    def test_the_split_follows_keys_that_are_not_utf8(self):
        """The chunk key, the inventory key, paths and hashes of the newest run are all bad."""
        key, inventory, path, content = (b"CANARY-\xff-" + kind for kind in (b"chunk", b"inventory", b"path", b"hash"))
        t = "CAST(? AS TEXT)"
        self.build(RUNS + "CREATE TABLE test_declarations(inventory_key TEXT, path TEXT, blob_sha TEXT, title TEXT);", [
            ("INSERT INTO runs VALUES(1,'succeeded','manual',1)", ()),
            (f"INSERT INTO code_snapshots VALUES(1,{t})", (key,)),
            (f"INSERT INTO run_test_inventory VALUES(1,{t})", (inventory,)),
            (f"INSERT INTO snapshot_files VALUES(1,{t},'sha')", (path,)),
            (f"INSERT INTO file_chunks VALUES({t},'sha',{t},?,{t})", (key, path, "a\0", content)),
            (f"INSERT INTO file_chunks VALUES('old','sha',{t},?,'h')", (path, "b\0")),
            (f"INSERT INTO test_declarations VALUES({t},{t},'sha',?)", (inventory, path, "c\0")),
            (f"INSERT INTO chunk_store(content_hash,text_z) VALUES({t},?)", (content, z("d\0"))),
            ("INSERT INTO chunk_store(content_hash,text_z) VALUES('h',?)", (z("e\0"),)),
            (f"INSERT INTO quality_file_facts VALUES('p',{t},'sha',{t},?)", (key, path, z(json.dumps(["\0"])))),
        ])
        code, out = self.bytes_run("--compressed")
        self.assertEqual(code, 1, out)
        for line in ("file_chunks.symbol: rows=2 raw=2 escape=0 | current raw=1 escape=0 | history raw=1 escape=0",
                     "test_declarations.title: rows=1 raw=1 escape=0 | current raw=1 escape=0 | history raw=0 escape=0",
                     "chunk_store.text_z: rows=2 raw=2 not_decompressed=0 | current raw=1 | history raw=1",
                     "quality_file_facts.facts: rows=1 escape=1 not_decompressed=0 | current escape=1 | history escape=0"):
            self.assertIn(line, out.splitlines())

    def test_a_clean_database_with_bytes_that_are_not_utf8_exits_0(self):
        self.build(self.SCHEMA, [("INSERT INTO test_judgments VALUES(CAST(? AS TEXT))", (b"CANARY-\xff",))])
        code, out = self.bytes_run("--compressed")
        self.assertEqual(code, 0, out)

    def test_a_schema_name_that_is_not_utf8_exits_2(self):
        self.build("CREATE TABLE test_judgments(zzz TEXT); INSERT INTO test_judgments VALUES('CANARY' || char(0));"
                   "PRAGMA writable_schema=ON;"
                   "UPDATE sqlite_schema SET sql=CAST(replace(CAST(sql AS BLOB), 'zzz', X'fffefd') AS TEXT);")
        done = subprocess.run([sys.executable, "-I", str(NUL_SCRIPT), "--at-rest", str(self.db)],
                              capture_output=True, timeout=120)
        self.assertEqual((done.returncode, done.stdout, done.stderr),
                         (2, b"PARTIAL: the run ended on an error; any counts above are not complete\n", b"error: UnicodeEncodeError\n"))

    def test_a_database_in_another_encoding_exits_2(self):
        self.build("PRAGMA encoding='UTF-16le'; CREATE TABLE test_judgments(note TEXT);")
        self.assertEqual(self.counted(NUL_SCRIPT), (2, "error: the encoding of this database is not UTF-8\n"))

    def test_an_error_of_sqlite_exits_2_with_its_type_only(self):
        self.build("CREATE TABLE chunk_store(id INTEGER PRIMARY KEY, other TEXT, text_z BLOB);")  # no content_hash
        self.assertEqual(self.counted(NUL_SCRIPT, "--chunks"),
                         (2, "error: OperationalError SQLITE_ERROR\nPARTIAL: the run ended on an error; any counts above are not complete\n"))


class OverLimit(Case):
    def schema(self, without=()):
        columns = {}
        for table, checks in p4.CHECKS.items():
            for _, _, needs, _ in checks:
                columns.setdefault(table, {}).update(dict.fromkeys(needs))
        return "".join(f"CREATE TABLE {t}({', '.join(c + ' TEXT' for c in cs if f'{t}.{c}' not in without)});"
                       for t, cs in columns.items() if t not in without)

    def lines(self, out):
        """The count lines of an output: what is printed before the number, and the number."""
        return dict(line.rsplit("|", 1) for line in out.splitlines() if "|" in line)

    def value(self, length):
        return ("CANARY" + "x" * length)[:length]

    def test_a_clean_database_with_values_at_the_limit(self):
        rows = [(f"INSERT INTO {t}({c}) VALUES(?)", (self.value(n),))
                for t, limits in p4.LIMITS for c, n in limits if (t, c, n) != ("users", "username", 2600)
                and c not in p4.NAMES.get(t, ())]
        self.build(self.schema(), rows)
        code, out = self.counted(P4_SCRIPT)
        self.assertEqual(code, 0, out)
        self.assertEqual({n for what, n in self.lines(out).items() if "2600" not in what}, {"0"})
        self.assertIn("counts_over=0 not_finished=0 not_looked=0 expected_tables=27/27 ", out)
        self.assertNotIn("PARTIAL", out)

    def test_one_value_over_each_limit(self):
        expected, rows = [], []
        for table, limits in p4.LIMITS:
            longest = {}
            for column, n in limits:
                longest[column] = max(n, longest.get(column, 0))
                expected.append(f"{table}|{column}|{n}")
            for column, n in longest.items():  # one row a column; the longest is over both limits of users
                rows.append((f"INSERT INTO {table}({column}) VALUES(?)", (self.value(n + 1),)))
        self.build(self.schema(), rows)
        code, out = self.counted(P4_SCRIPT)
        self.assertEqual(code, 1, out)
        lines = self.lines(out)
        self.assertEqual({what: lines[what] for what in expected}, dict.fromkeys(expected, "1"))

    def one_value_cases(self):
        """For each new count: the lines that one bad value raises, a row near the edge that raises none, the bad one."""
        def row(table, **values):
            return (f"INSERT INTO {table}({', '.join(values)}) VALUES({', '.join('?' * len(values))})",
                    tuple(values.values()))

        def sources(branch="main", impl="main", spec="", url=""):
            return row("settings", **{"class": "sources", "json": json.dumps({
                "branches": [{"name": branch, "label": "CANARY"}], "impl_branch": impl, "spec_repo_url": spec,
                "impl_repo_url": url, "feature_sets": []})})

        cases = []
        for table, limits in p4.LIMITS:
            for column, n in dict(limits).items() if table != "users" else [("username", 255), ("username", 2600)]:
                name = f"{table}|{column}|{n} once U+0000 is U+FFFD"
                # One U+0000 adds two bytes: n-2 bytes with it stay within n, n-1 do not.
                if column in p4.NAMES.get(table, ()):  # two-byte characters: under 1,000 of them
                    def filled(size):
                        return "é" * ((size - 1) // 2) + "x" * ((size - 1) % 2) + "\0"
                else:
                    def filled(size):
                        return self.value(size - 1) + "\0"
                cases.append(([name], row(table, **{column: filled(n - 2)}), row(table, **{column: filled(n - 1)})))
        for table, columns in p4.NAMES.items():
            for column in columns:
                for bad in ("x" * 1001, "\0" + "x" * 1000):  # under the byte limit: this count alone
                    once = [f"{table}|{column}|1200 once U+0000 is U+FFFD"] if "\0" in bad and len(bad) > 1198 else []
                    cases.append(([f"{table}|{column}|1000 characters", *once],
                                  row(table, **{column: "x" * 999}), row(table, **{column: bad})))
        for table, column in [(table, column) for table, columns in p4.NAMES.items() for column in columns]:
            both = f"{table}|{','.join(p4.NAMES[table])}|"
            for bad in ("x" * 1000, "x" * 500 + "\0" + "y" * 499):  # SQLite's length() stops at the U+0000
                cases.append(([both + "exactly 1000 characters"], row(table, **{column: "x" * 999}),
                              row(table, **{column: bad})))
            cases.append(([both + "holds [redacted]"], row(table, **{column: "CANARY [redacted"}),
                          row(table, **{column: "CANARY [redacted] CANARY"})))
        for table, columns in p4.TIMES.items():
            for column in columns:
                for bad in ("2026-01-01T10:00:00+00:00", "2026-01-01T10:00:00Z\0CANARY", "1767261600"):
                    cases.append(([f"{table}|{column}|not YYYY-MM-DDTHH:MM:SSZ"],
                                  row(table, **{column: "2026-01-01T10:00:00Z"}), row(table, **{column: bad})))
        branch, owner, name = (f"settings|{column}|{what}" for column, what in p4.SETTINGS)
        cases += [
            ([branch], sources(branch="é" * 256), sources(branch="é" * 257)),
            ([branch], sources(impl="b" * 512), sources(impl="b" * 513)),
            ([owner], sources(url="https://h/" + "o" * 100 + "/r"), sources(url="https://h/" + "o" * 101 + "/r")),
            ([name], sources(spec="https://h/o/" + "r" * 100 + ".git"), sources(spec="https://h/o/" + "r" * 101)),
        ]
        return cases

    def test_each_new_count_with_one_value_and_with_none(self):
        self.build(self.schema())
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            empty = conn.serialize()
        covered = set()
        for expected, good, bad in self.one_value_cases():
            # A name over 2,600 bytes, or nearly, is over the 255 bytes of a new user too.
            also = ["users|username|255"] if expected[0].startswith("users|username|2600 ") else []
            for row, raised in ((good, also), (bad, expected + also)):
                with self.subTest(expected[0], bad=row is bad):
                    self.db.write_bytes(empty)
                    with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
                        conn.execute(*row)
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = p4.main(["--at-rest", str(self.db)])
                    self.assertNotIn("CANARY", out.getvalue())
                    lines = self.lines(out.getvalue())
                    over = {what for what, n in lines.items() if n != "0"}
                    self.assertEqual(over, set(raised))
                    self.assertEqual(code, int(any(n != "0" for n in lines.values())))
            covered.update(expected)
        counts = {f"{t}|{column}|{what}" for t, checks in p4.CHECKS.items() for column, what, _, _ in checks}
        limits = {f"{t}|{c}|{n}" for t, pairs in p4.LIMITS for c, n in pairs}
        groups = "ci_report_entries|path|groups equal in the first 1000 characters"
        self.assertEqual(counts - limits - covered, {groups})

    def test_groups_of_entries_that_would_merge(self):
        entry = "INSERT INTO ci_report_entries(repository, artifact_id, path) VALUES(?,?,?)"
        head = "CANARY" + "é" * 994
        what = "ci_report_entries|path|groups equal in the first 1000 characters"
        apart = [(entry, ("o/r", 1, head + "a")), (entry, ("o/r", 2, head + "b")), (entry, ("o/s", 1, head + "c")),
                 (entry, ("o/r", 1, head[:-1] + "a")), (entry, ("o/r", 1, head[:-1] + "b"))]
        self.build(self.schema(), apart)
        self.assertEqual(self.lines(self.counted(P4_SCRIPT)[1])[what], "0")
        for pair in ((head + "a", head + "b"), ("x\0" + head + "a", "x\ufffd" + head + "b"),
                     ("\0" + "x" * 999, "\0" + "x" * 1000),  # 1,000 bytes, and one that is cut to the same
                     ("\0" + "x" * 999, "\ufffd" + "x" * 999), ("CANARY\0", "CANARY\ufffd")):
            self.db.unlink()
            self.build(self.schema(), [*apart, *((entry, ("o/r", 7, path)) for path in pair)])
            code, out = self.counted(P4_SCRIPT)
            self.assertEqual((code, self.lines(out)[what]), (1, "1"), out)

    def test_stored_sources_that_cannot_be_read_are_not_a_zero(self):
        for text in ("CANARY not json", '{"CANARY": 1}', "[]"):
            self.db.unlink(missing_ok=True)
            self.build(self.schema(), [("INSERT INTO settings VALUES('sources', ?)", (text,))])
            code, out = self.counted(P4_SCRIPT)
            self.assertEqual(code, 2, out)
            self.assertIn("settings|sources repository name|100 characters|unreadable", out)
            self.assertIn("NOT LOOKED (missing, unreadable or failed): settings (unreadable)", out)
            self.assertIn("PARTIAL", out)

    def stored_sources(self, url):
        self.db.unlink(missing_ok=True)
        self.build(self.schema(), [("INSERT INTO settings VALUES('sources', ?)", (json.dumps(
            {"branches": [{"name": "main"}], "impl_branch": "b" * 513, "spec_repo_url": "", "impl_repo_url": url}),))])
        code, out = self.counted(P4_SCRIPT)
        lines = self.lines(out)
        return code, out, [lines[f"settings|{column}|{what}"] for column, what in p4.SETTINGS]

    def test_a_repository_url_that_the_product_accepts_is_read(self):
        long = "https://github.com/" + "o" * 101 + "/" + "r" * 101
        for url in (long, long + ".git", long + "/", "HTTPS://GitHub.com:443/" + "o" * 101 + "/" + "r" * 101):
            with self.subTest(url[-8:]):
                self.assertEqual(self.stored_sources(url)[2], ["1", "1", "1"])
        for url in ("https://github.com/o/" + "r" * 100 + ".git", "", "  "):
            self.assertEqual(self.stored_sources(url)[2], ["1", "0", "0"])

    def test_a_repository_url_that_gives_no_owner_and_name_is_not_a_zero(self):
        for url in ("git@github.com:CANARY/name.git", "CANARY/name", "https://github.com/CANARY",
                    "https://github.com/a/b/CANARY", "ssh://git@github.com/CANARY/name", "http://github.com/CANARY/name",
                    "https://token@github.com/CANARY/name", "https://github.com/CANARY/name?x",
                    "<rejected by the repository URL policy>", "https://[CANARY/name/x"):
            with self.subTest(url):
                code, out, numbers = self.stored_sources(url)
                self.assertEqual((code, numbers), (2, ["1", "unreadable", "unreadable"]))
                self.assertIn("NOT LOOKED (missing, unreadable or failed): settings (unreadable)\n", out)

    def test_a_count_that_fails_loses_no_other(self):
        """The groups statement, then the sums of one table."""
        rows = [("INSERT INTO ci_report_entries(path) VALUES(?)", ("CANARY" + "x" * 1200,)),
                ("INSERT INTO users(username) VALUES(?)", ("CANARY" + "x" * 300,))]
        self.build(self.schema(), rows)
        for how in ("SELECT missing_function()", "missing_function(path)"):
            checks = list(p4.CHECKS["ci_report_entries"])
            position = next(i for i, c in enumerate(checks) if c[3].startswith("SELECT") == how.startswith("SELECT"))
            checks[position] = (*checks[position][:3], how)
            out = io.StringIO()
            with mock.patch.dict(p4.CHECKS, {"ci_report_entries": checks}), contextlib.redirect_stdout(out):
                self.assertEqual(p4.main(["--at-rest", str(self.db)]), 2)
            text = out.getvalue()
            self.assertIn("ci_report_entries (failed: OperationalError SQLITE_ERROR)", text)
            self.assertEqual(self.lines(text)["users|username|255"], "1")
            self.assertEqual(self.lines(text)[f"ci_report_entries|{checks[position][0]}|{checks[position][1]}"], "failed")
            self.assertNotIn("CANARY", text)
            self.assertNotIn("missing_function", text)

    def test_a_missing_table_or_column_is_named_and_exits_2(self):
        for gone, line in (("run_feature_sets", "run_feature_sets|key|1100|absent"),
                           ("ci_newest.created_at", "ci_newest|created_at|not YYYY-MM-DDTHH:MM:SSZ|absent")):
            self.db.unlink(missing_ok=True)
            self.build(self.schema(without=(gone,)))
            code, out = self.counted(P4_SCRIPT)
            self.assertEqual(code, 2, out)
            self.assertIn(line, out.splitlines())
            self.assertIn(f"NOT LOOKED (missing, unreadable or failed): {gone}\n", out)
            self.assertIn("counts_over=0 not_finished=0 not_looked=1 ", out)

    def test_bytes_are_counted_and_not_characters(self):
        self.build(self.schema(), [("INSERT INTO ci_runs(branch) VALUES(?)", ("é" * 257,))])
        code, out = self.counted(P4_SCRIPT)
        self.assertEqual(code, 1)
        self.assertIn("ci_runs|branch|512|1", out)

    def test_paths_that_are_not_utf8_are_counted(self):
        self.build(self.schema(), [("INSERT INTO file_index(path) VALUES(CAST(? AS TEXT))", (b"CANARY\xff" * 200,))])
        code, out = self.counted(P4_SCRIPT)
        self.assertEqual(code, 1, out)
        self.assertIn("file_index|path|1024|1", out)

    def test_no_table_is_counted_after_the_time_limit(self):
        """Small tables never reach the progress handler: the deadline is looked at before each."""
        self.build(self.schema(), [(f"INSERT INTO {t}(path) VALUES(?)", (self.value(1201),))
                                   for t in ("ci_report_entries", "file_index")])
        out = io.StringIO()
        clock = types.SimpleNamespace(monotonic=lambda: 1e9 if "ci_report_entries|path" in out.getvalue() else 0.0)
        with mock.patch.object(p4, "time", clock), contextlib.redirect_stdout(out):
            self.assertEqual(p4.main(["--at-rest", str(self.db)]), 2)
        self.assertIn("ci_report_entries|path|1200|1", out.getvalue())
        self.assertNotIn("file_index|path", out.getvalue())
        self.assertIn("NOT FINISHED (time limit): chunk_signals, file_index, ", out.getvalue())

    def test_a_partly_wrong_file_is_visible(self):
        self.build("CREATE TABLE users(username TEXT); CREATE TABLE ci_runs(workflow_key TEXT);")
        code, out = self.counted(P4_SCRIPT)
        self.assertEqual(code, 2, out)
        self.assertIn("ci_runs|branch|512|absent", out)
        self.assertIn("NOT LOOKED (missing, unreadable or failed): ", out)
        self.assertIn("expected_tables=2/27 ", out)

    def large(self, table, column):
        return ("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<100000)"
                f" INSERT INTO {table}({column}) SELECT 'CANARY' || i FROM n", ())

    def test_the_time_limit(self):
        self.build(self.schema(), [self.large("ci_case_names", "name")])
        code, out = self.counted(P4_SCRIPT, "--limit-seconds", "0")
        self.assertEqual(code, 2, out)
        self.assertIn("NOT FINISHED (time limit): ci_case_names", out)
        self.assertIn("PARTIAL", out)

    def test_an_unfinished_run_with_findings_exits_2(self):
        self.build(self.schema(), [("INSERT INTO ci_case_names(name) VALUES(?)", (self.value(1201),)),
                                   self.large("ci_report_entries", "path")])
        out = io.StringIO()
        # The time is over as soon as the first table is reported.
        clock = types.SimpleNamespace(monotonic=lambda: 1e9 if "ci_case_names|name" in out.getvalue() else 0.0)
        with mock.patch.object(p4, "time", clock), contextlib.redirect_stdout(out):
            self.assertEqual(p4.main(["--at-rest", str(self.db)]), 2)
        self.assertIn("ci_case_names|name|1200|1", out.getvalue())
        self.assertIn("NOT FINISHED (time limit): ci_report_entries", out.getvalue())


if __name__ == "__main__":
    unittest.main()
