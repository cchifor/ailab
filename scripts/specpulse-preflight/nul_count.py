"""Count the stored texts that PostgreSQL cannot hold (U+0000), in one SQLite database file. It changes nothing.

    python nul_count.py [--chunks | --compressed] [--at-rest] [--limit-seconds N] DATABASE

Python's standard library only. Output on stdout: one line for each (table, column) with a finding, then the tables
left out, then a summary. It prints counts and names from the schema, never a value or stored text, and no row id but those of the two runs. An error
is shown by its type and SQLite's code only, never by its text, which can quote stored data.
Exit: 0 finished, no finding; 1 finished, findings; 2 an error, or a run that was not finished (its counts are printed
and are partial). A file that holds none of the expected tables is an error. The summary says how many of the expected
tables and columns were read (`expected_tables`, `expected_columns`).

What it counts, in every column of every ordinary table, whatever its declared type (SQLite stores text in any):

  raw     rows whose text holds the character U+0000. The test is on the bytes, `instr(CAST(c AS BLOB), X'00')`,
          because SQLite's `length` and `quote` stop at the first NUL.
  escape  rows whose JSON text spells the character, as backslash u 0 0 0 0. `\\\\u0000` in JSON is an escaped backslash
          followed by plain text, and is not counted: every pair of backslashes is taken out from left to right first,
          so only a backslash that begins an escape is left. JSON columns are those of `JSON_COLUMNS` below. In any other
          column a text counts when it begins with { or [ and `json_valid` accepts it; the line then says `guessed`.

Each count is split when the schema allows it: `current` are rows that either of two runs refers to, `history` is the
rest. `successful_run` is the newest analysis run (neither a gate nor a validation) with status succeeded or
succeeded_with_warnings. `validation_base_run` is the newest analysis run with a validation summary, `partial` ones too:
a validation builds the pairs of its base run again. The summary gives both ids, or `none`. `SPLIT` holds the condition of each table. "not split" stands where no cheap reference exists (`agent_calls`, the
CI report tables, `validation_attempts`, `validation_calls`, the quality results, the logs of requests), or where there
is no such run; "split failed" means that the statement of the split did not work, which is a fault to look into. Every
statement of the split is compiled before the count, without reading rows: the line `split_statements=N/M compiled` names
those that did not. The split is a second statement, over the columns with a finding only, so a clean database costs nothing more;
beside a writer the two statements may see different rows, and history is then never shown below zero.

Compressed columns are read with `--chunks` (`chunk_store.text_z` alone) or `--compressed` (all of `COMPRESSED`). Each value is
`zlib.compress` of UTF-8 text. For texts (`chunk_store.text_z`, `test_source_files.text_z`) the script looks for a zero byte. For
JSON (`agent_calls.request_z`, `validation_revisions.snapshot`, `chunk_terms.terms_z`, `quality_file_facts.facts`) it looks for the
escape, because a JSON writer never leaves the raw character. `agent_calls.response_z` is a provider's text, usually JSON:
both are counted. An escape inside JSON that is itself a string of another JSON text (the input of a validation request) is written
with two backslashes and is not counted. These columns stay binary on PostgreSQL: a finding there does not stop a
load, it shows what a reader will meet. The search table `chunk_fts` holds no readable text; `chunk_store.text_z` is the
only way to see a NUL in the text of a chunk.

Stored text need not be UTF-8 (a repository path is bytes). It is read with `surrogateescape`, so no value fails to
decode, and a text read from the file is bound back as its bytes with `+CAST(? AS TEXT)`; the `+`
keeps a composite key index in use for all of its columns. The values stay in memory. A
schema name that cannot be printed ends the run (exit 2), and so does a database whose encoding is not UTF-8.

Left out: virtual tables (a query runs their module, and their content is held elsewhere), their shadow tables (binary
index data of the module), views (they repeat tables) and SQLite's own tables (`sqlite_...`).

Is it safe beside the running server? No statement here can write: the file is opened with `mode=ro`, `PRAGMA query_only` is
on, and an authorizer refuses everything except SELECT, reading a column, a function and two schema pragmas. The database
and its `-wal` file are not written. **The `-shm` file is another matter.** It is the shared index of the WAL. A `mode=ro`
connection still opens it for writing: it takes its locks there and may set a read mark, as every reader does. That is normal
beside a running server. If no process has the database open, a `mode=ro` connection CREATES an empty `-wal` and a `-shm`
beside the file, and leaves them there. So:

  - on the live file, use it only while the server runs (its two files then exist already);
  - safer, and advised: run it with `--at-rest` on the newest file of the backup directory. `--at-rest` adds
    `immutable=1`: SQLite then takes no lock and opens or creates no other file. It is only right for a file that nobody
    writes, so it is refused when a `-wal`, `-shm` or `-journal` file stands beside it.

Each table is one statement, so a read mark is held for one table at a time, not for the whole run; the tables are therefore
not all of one instant. While a mark is held the server's writes go on, but the WAL cannot be restarted and grows. The compressed
columns are read in small batches, one row in memory at a time. Measured on a synthetic file of 1.15 GB whose largest table has 4 million rows, SQLite 3.40.1: 31 s for
the run and 24 s for the longest statement with a cold cache, 8.5 s and 7 s with a warm one. In proportion, about 85 s for the
longest statement on a 4 GB file (an estimate; slower storage takes longer). The summary gives the longest single statement of
the run. `--limit-seconds` (default 600) ends the run,
interrupting the statement at work, and names the tables that were not finished.
"""

import argparse
import contextlib
import os
import re
import signal
import sqlite3
import sys
import time
import zlib
from pathlib import Path
from urllib.parse import quote

JSON_COLUMNS = {
    ("adapter_rows", "json"), ("agent_calls", "attempts_json"), ("agent_calls", "fallbacks_json"),
    ("assessments", "cited_json"), ("assessments", "missing_json"), ("code_snapshots", "stats_json"),
    ("gate_results", "summary_json"), ("insights", "answer_json"), ("insights", "figures_json"),
    ("jobs", "reasons_json"), ("judgement_epochs", "estimate_json"), ("mcp_config", "blocked_epochs"),
    ("metric_publications", "measures"), ("metrics", "detail"), ("model_accounts", "metadata"),
    ("quality_collections", "provenance"), ("quality_config", "settings"), ("quality_jobs", "options"),
    ("quality_receipts", "inputs"), ("quality_results", "detail"), ("quality_results", "summary"),
    ("quality_runs", "provenance"), ("quality_sets", "detail"), ("quality_sets", "summary"),
    ("requirement_context", "json"), ("requirements", "heading_path"), ("requirements", "signals_json"),
    ("run_requirement_status", "triggers_json"), ("run_requirement_validation", "detail"), ("run_stages", "detail"),
    ("run_test_evidence_counts", "counts_json"), ("run_test_inventory", "counts_json"), ("run_test_results", "detail"),
    ("run_validation_summary", "counts_json"), ("runs", "manifest_json"), ("settings", "json"),
    ("slices", "candidates_json"), ("slices", "exclusions_json"), ("spec_docs", "warnings_json"),
    ("test_declarations", "suite"), ("test_declarations", "tags"), ("test_reviews", "findings"),
    ("test_verdicts", "findings"), ("validation_attempts", "payload"), ("validation_calls", "plan"),
    ("validation_revisions", "delta"), ("workspace_connections", "metadata"),
}  # fmt: skip

LEFT_OUT = {"virtual": "virtual table", "shadow": "shadow table of a virtual table", "view": "view"}
SIBLINGS = ("-wal", "-shm", "-journal")
BATCH = 500
CHUNKS = "chunk_store"

# table, column, key (the order of reading), columns that name the row for the split, what is looked for, rows a batch
COMPRESSED = (
    ("chunk_store", "text_z", ("id",), ("content_hash",), ("raw",), BATCH),
    ("test_source_files", "text_z", ("norm_hash",), ("norm_hash",), ("raw",), 100),
    ("chunk_terms", "terms_z", ("search_version", "content_hash"), ("content_hash",), ("escape",), BATCH),
    ("quality_file_facts", "facts", ("profile", "chunk_key", "blob_sha", "path"), ("chunk_key", "blob_sha", "path"),
     ("escape",), 100),
    ("validation_revisions", "snapshot", ("run_id",), ("base_run",), ("escape",), 5),
    ("agent_calls", "request_z", ("id",), (), ("escape",), 50),
    ("agent_calls", "response_z", ("id",), (), ("raw", "escape"), BATCH),
)
CHUNK_SET = ("SELECT DISTINCT c.content_hash FROM snapshot_files f JOIN file_chunks c ON c.chunk_key=:chunk_key"
             " AND c.blob_sha=f.blob_sha AND c.path=f.path WHERE f.snapshot_id=:snapshot")
REFERRED = {
    "chunk_store": CHUNK_SET, "chunk_terms": CHUNK_SET,
    "test_source_files": "SELECT DISTINCT i.norm_hash FROM snapshot_files f JOIN file_index i ON i.chunk_key=:chunk_key"
                         " AND i.blob_sha=f.blob_sha AND i.path=f.path WHERE f.snapshot_id=:snapshot",
    "quality_file_facts": "SELECT :chunk_key, blob_sha, path FROM snapshot_files WHERE snapshot_id=:snapshot",
    "validation_revisions": "SELECT :run",
}

# The rows (alias t) that one run refers to; `either` asks it of both runs.
IN_SNAPSHOT = ("EXISTS (SELECT 1 FROM snapshot_files f WHERE f.snapshot_id=:snapshot AND f.path=t.path"
               " AND f.blob_sha=t.blob_sha)")
OF_FILE = f"t.chunk_key=:chunk_key AND {IN_SNAPSHOT}"
OF_INVENTORY = f"t.inventory_key=:inventory_key AND {IN_SNAPSHOT}"
OF_SET = "t.set_id IN (SELECT set_id FROM run_test_results WHERE run_id=:run)"
OF_VERSION = "(t.req_key,t.version_hash) IN (SELECT req_key,version_hash FROM requirements WHERE run_id=:run)"
SPLIT = {
    **dict.fromkeys((
        "adapter_rows", "metrics", "quality_collections", "quality_receipts", "quality_runs", "quality_sets", "requirements",
        "run_churn", "run_commit_files", "run_commits", "run_feature_sets", "run_logs", "run_requirement_status",
        "run_requirement_validation", "run_stages", "run_test_candidates", "run_test_evidence", "run_test_evidence_counts",
        "run_test_inventory", "run_test_results", "run_validation_cases", "run_validation_status", "run_validation_summary",
        "spec_docs"), "t.run_id=:run"),
    **dict.fromkeys(("model_accounts", "quality_config", "settings", "workspace_connections"), "1"),
    "runs": "t.id=:run", "code_snapshots": "t.id=:snapshot", "snapshot_files": "t.snapshot_id=:snapshot",
    "file_index": OF_FILE, "file_chunks": OF_FILE, "chunk_signals": OF_FILE,
    "test_inventory_files": OF_INVENTORY, "test_declarations": OF_INVENTORY,
    "test_results": OF_SET, "test_result_requirements": OF_SET, "test_exemptions": OF_SET,
    "test_result_sets": "t.id IN (SELECT set_id FROM run_test_results WHERE run_id=:run)",
    "requirement_context": "t.context_hash IN (SELECT context_hash FROM requirements WHERE run_id=:run)",
    "requirement_expansions": OF_VERSION, "profile_expansions": OF_VERSION,
    "assessments": "t.id IN (SELECT assessment_id FROM run_requirement_status WHERE run_id=:run)",
    "slices": "t.id IN (SELECT slice_id FROM evidence_states WHERE id IN (SELECT evidence_state_id FROM"
              " run_requirement_status WHERE run_id=:run UNION SELECT a.evidence_state_id FROM run_requirement_status s"
              " JOIN assessments a ON a.id=s.assessment_id WHERE s.run_id=:run))",
    "test_judgments": "t.pair_key IN (SELECT pair_key FROM run_test_candidates WHERE run_id=:run)",
    "test_verdicts": "t.verdict_key IN (SELECT verdict_key FROM run_requirement_validation WHERE run_id=:run)",
    "validation_revisions": "t.base_run=:run", "validation_decisions": "t.base_run=:run", "insights": "t.to_run=:run",
}


def _authorize(action, first, second, database, source):
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and (first in ("table_list", "table_xinfo") or first == "encoding" and not second):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def open_database(path, at_rest):
    uri = "file:" + quote(Path(path).resolve().as_posix()) + "?mode=ro" + ("&immutable=1" if at_rest else "")
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    conn.text_factory = lambda data: data.decode("utf-8", "surrogateescape")  # no stored text fails to decode
    conn.execute("PRAGMA query_only=ON")
    conn.set_authorizer(_authorize)
    return conn


def _name(text):
    return '"' + text.replace('"', '""') + '"'


def _bind(sql, parameters):
    """The statement and its parameters with every text bound as its bytes: the driver cannot encode a text that was
    not UTF-8 in the file. SQLite reads `CAST(blob AS TEXT)` as text without checking it.
    The unary `+` takes the affinity of the CAST away: with it, a row value comparison uses one column of the index only."""
    def raw(value):
        return value.encode("utf-8", "surrogateescape") if isinstance(value, str) else value

    if isinstance(parameters, dict):
        for name, value in parameters.items():
            if isinstance(value, str):
                sql = re.sub(rf":{name}\b", f"+CAST(:{name} AS TEXT)", sql)
        return sql, {name: raw(value) for name, value in parameters.items()}
    if parameters:
        first, *rest = sql.split("?")
        marks = ("+CAST(? AS TEXT)" if isinstance(value, str) else "?" for value in parameters)
        sql = first + "".join(mark + part for mark, part in zip(marks, rest, strict=True))
    return sql, tuple(map(raw, parameters))


def tables(conn):
    """The ordinary tables with their columns, and the names left out with the reason."""
    kept, left = [], []
    listed = conn.execute("PRAGMA table_list").fetchall()
    for _, table, kind, *_ in sorted((r for r in listed if r[0] == "main"), key=lambda r: r[1]):
        table.encode()  # names are printed: one that is not UTF-8 ends the run here
        if table.startswith("sqlite_"):
            left.append((table, "kept by SQLite"))
        elif kind in LEFT_OUT:
            left.append((table, LEFT_OUT[kind]))
        else:
            columns = [name for _, name, _, _, _, _, hidden in conn.execute(f"PRAGMA table_xinfo({_name(table)})")
                       if hidden != 1]
            for column in columns:
                column.encode()
            if columns:
                kept.append((table, columns))
    return kept, left


def tests(table, column):
    """The SQL conditions of a raw NUL and of the JSON escape in one column."""
    c = _name(column)
    raw = f"typeof({c})='text' AND instr(CAST({c} AS BLOB),X'00')>0"
    # The first test is quick and rules out nearly every row; the second one tells the escaped backslash apart.
    escape = f"typeof({c})='text' AND instr({c},'\\u0000')>0 AND instr(replace({c},'\\\\','..'),'\\u0000')>0"
    if (table, column) not in JSON_COLUMNS:
        escape += f" AND substr({c},1,1) IN ('{{','[') AND json_valid({c})"
    return raw, escape


def statement(table, columns, only=None):
    """Rows, then raw and escape for each column; with `only`, of the rows (alias t) that meet it."""
    also = "" if only is None else f" AND ({only})"
    sums = [f"sum(CASE WHEN {test}{also} THEN 1 ELSE 0 END)" for column in columns for test in tests(table, column)]
    return f"SELECT {', '.join(['count(*)', *sums])} FROM {_name(table)} AS t"


ANALYSIS = "coalesce(r.trigger,'') NOT IN ('gate','validation')"
SUCCESSFUL_RUN = ("SELECT r.id, r.code_snapshot_id FROM runs r WHERE r.status IN ('succeeded','succeeded_with_warnings')"
                  f" AND {ANALYSIS} ORDER BY r.id DESC LIMIT 1")
# As the product chooses what a validation checks.
VALIDATION_BASE_RUN = ("SELECT r.id, r.code_snapshot_id FROM runs r JOIN run_validation_summary s ON s.run_id=r.id"
                       f" WHERE r.status IN ('succeeded','succeeded_with_warnings','partial') AND {ANALYSIS}"
                       " ORDER BY r.id DESC LIMIT 1")
PARAMETERS = ("run", "snapshot", "chunk_key", "inventory_key")


def either(table, runs):
    """The condition of `SPLIT` for the rows that one of the two runs refers to, and its parameters."""
    condition = SPLIT[table]
    other = re.sub(r":(\w+)", r":base_\1", condition)
    first, second = (run or dict.fromkeys(PARAMETERS) for run in runs)
    return f"({condition}) OR ({other})", {**first, **{f"base_{name}": value for name, value in second.items()}}


def compile_splits(conn, present):
    """Every statement of the split for the tables in the file, compiled and not run: how many, and which failed."""
    nothing = dict.fromkeys(PARAMETERS)
    statements = []
    for table in sorted(set(SPLIT) & present):
        condition, parameters = either(table, (None, None))
        statements.append((table, f"SELECT count(*) FROM {_name(table)} AS t WHERE {condition}", parameters))
    statements += [(f"{table} (referred)", REFERRED[table], nothing) for table in sorted(set(REFERRED) & present)]
    failed = []
    for label, sql, parameters in statements:
        try:
            conn.execute(f"EXPLAIN {sql}", parameters).fetchall()
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorname", "") != "SQLITE_ERROR":
                raise
            failed.append(label)
    return len(statements), failed


def newest_run(conn, query):
    """The parameters of `SPLIT` for the run that `query` chooses; None when there is none."""
    try:
        row = conn.execute(query).fetchone()
        if row is None:
            return None
        run, snapshot = row
        chunk = conn.execute(*_bind("SELECT chunk_key FROM code_snapshots WHERE id=?", (snapshot,))).fetchone()
        inventory = conn.execute(*_bind("SELECT inventory_key FROM run_test_inventory WHERE run_id=?", (run,))).fetchone()
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorname", "") != "SQLITE_ERROR":
            raise
        return None  # an old schema, or not this product's
    return {"run": run, "snapshot": snapshot, "chunk_key": chunk and chunk[0], "inventory_key": inventory and inventory[0]}


def _interrupted(exc):
    return getattr(exc, "sqlite_errorname", "") == "SQLITE_INTERRUPT"


def _shown(names, counts):
    return " ".join(f"{name}={n}" for name, n in zip(names, counts, strict=True))


def split_text(names, totals, current):
    """`current` is a list of counts, or the words that say why there is none."""
    if isinstance(current, str):
        return f" | {current}"
    history = [max(0, total - now) for total, now in zip(totals, current, strict=True)]
    return f" | current {_shown(names, current)} | history {_shown(names, history)}"


class Report:
    """The state of one count: what was found, what took longest, what was not finished."""

    def __init__(self, conn, ends):
        self.conn, self.ends = conn, ends
        self.findings = self.read = 0
        self.longest, self.slowest, self.unfinished = 0.0, "none", []
        self.tables_done, self.columns_done = set(), set()

    def late(self):
        return time.monotonic() > self.ends

    def ask(self, name, sql, parameters=()):
        start = time.monotonic()
        try:
            return self.conn.execute(*_bind(sql, parameters)).fetchall()
        finally:
            spent = time.monotonic() - start
            if spent > self.longest:
                self.longest, self.slowest = spent, name

    def rows(self, name, sql, parameters):
        """The rows one at a time: a compressed value can be large, and a batch of them larger."""
        start = time.monotonic()
        try:
            yield from self.conn.execute(*_bind(sql, parameters))
        finally:
            spent = time.monotonic() - start
            if spent > self.longest:
                self.longest, self.slowest = spent, name

    def split(self, table, columns, runs):
        """For each column its current counts, or the words for "none"."""
        if not any(runs) or table not in SPLIT:
            return dict.fromkeys(columns, "not split")
        try:
            condition, parameters = either(table, runs)
            _, *counts = self.ask(table, statement(table, columns, condition), parameters)[0]
        except sqlite3.OperationalError as exc:
            if _interrupted(exc):
                self.unfinished.append(f"{table} (split)")
                return dict.fromkeys(columns, "split not finished")
            return dict.fromkeys(columns, "split failed")
        return dict(zip(columns, zip(counts[::2], counts[1::2], strict=True), strict=True))

    def table(self, table, columns, runs):
        if self.late():
            self.unfinished.append(table)
            return
        try:
            rows, *counts = self.ask(table, statement(table, columns))[0]
        except sqlite3.OperationalError as exc:
            if not _interrupted(exc):
                raise
            self.unfinished.append(table)
            return
        self.read += 1
        self.tables_done.add(table)
        self.columns_done.update((table, column) for column in columns)
        found = {column: pair for column, *pair in zip(columns, counts[::2], counts[1::2], strict=True) if any(pair)}
        if not found:
            return
        current = self.split(table, list(found), runs)
        for column, pair in found.items():
            self.findings += 1
            guessed = " (guessed)" if pair[1] and (table, column) not in JSON_COLUMNS else ""
            names = ("raw", "escape")
            print(f"{table}.{column}: rows={rows} {_shown(names, pair)}{guessed}{split_text(names, pair, current[column])}",
                  flush=True)

    def compressed(self, table, column, key, naming, wanted, size, runs):
        name, order = f"{table}.{column}", ",".join(key)
        rows = broken = 0
        hits = []  # the naming columns of each finding, and what was found: kept in memory only
        after, state = None, ""
        try:
            while True:
                if self.late():
                    state = " (not finished)"
                    break
                where = "" if after is None else f" AND ({order})>({','.join('?' * len(key))})"
                sql = (f"SELECT {column},{','.join((*key, *naming))} FROM {table} WHERE {column} IS NOT NULL"
                       f"{where} ORDER BY {order} LIMIT {size}")
                before = rows
                for data, *names in self.rows(name, sql, after or ()):
                    after = tuple(names[:len(key)])
                    rows += 1
                    try:
                        text = zlib.decompress(data)
                    except (zlib.error, TypeError):
                        broken += 1
                        continue
                    seen = {"raw": b"\0" in text, "escape": "escape" in wanted and b"\\u0000" in text
                            and b"\\u0000" in text.replace(b"\\\\", b"..")}
                    if any(seen[w] for w in wanted):
                        hits.append((tuple(names[len(key):]), [int(seen[w]) for w in wanted]))
                if rows == before:
                    break
        except sqlite3.OperationalError as exc:
            if not _interrupted(exc):
                raise
            state = " (not finished)"
        if state:
            self.unfinished.append(name)
        else:
            self.columns_done.add((table, column))
        if not hits and not broken:
            return
        self.findings += 1
        totals = [sum(found[i] for _, found in hits) for i in range(len(wanted))]
        current = "not split"
        if hits and naming and any(runs):
            try:
                referred = {tuple(row) for run in runs if run for row in self.rows(name, REFERRED[table], run)}
                current = [sum(found[i] for named, found in hits if named in referred) for i in range(len(wanted))]
            except sqlite3.OperationalError as exc:
                current = "split failed"
                if _interrupted(exc):
                    self.unfinished.append(f"{name} (split)")
                    current = "split not finished"
        print(f"{name}: rows={rows}{state} {_shown(wanted, totals)} not_decompressed={broken}"
              f"{split_text(wanted, totals, current)}", flush=True)


def count(conn, *, compressed, limit):
    began = time.monotonic()
    asked = [part for part in COMPRESSED if compressed == "all" or compressed == "chunks" and part[0] == CHUNKS]
    expected_tables = {table for table, _ in JSON_COLUMNS} | set(SPLIT) | {part[0] for part in COMPRESSED}
    expected_columns = JSON_COLUMNS | {(part[0], part[1]) for part in asked}
    present = {row[1] for row in conn.execute("PRAGMA table_list") if row[0] == "main" and row[2] == "table"}
    if not expected_tables & present:
        print("error: none of the expected tables is in this file")
        return 2
    if conn.execute("PRAGMA encoding").fetchone()[0] != "UTF-8":  # CAST(blob AS TEXT) reads in the file's encoding
        print("error: the encoding of this database is not UTF-8")
        return 2
    report = Report(conn, began + limit)
    conn.set_progress_handler(report.late, 20000)
    kept, left = tables(conn)
    statements, failed = compile_splits(conn, present)
    runs = []
    for query in (SUCCESSFUL_RUN, VALIDATION_BASE_RUN):
        try:
            runs.append(newest_run(conn, query))
        except sqlite3.OperationalError as exc:
            if not _interrupted(exc):
                raise
            runs.append(None)  # the time is over already: every table is reported as not finished
    for table, columns in kept:
        report.table(table, columns, runs)
    held = {table for table, _ in kept}
    for part in asked:
        if part[0] in held:
            report.compressed(*part, runs)
    print("left out: " + ("; ".join(f"{name} ({why})" for name, why in left) or "none"))
    print(f"split_statements={statements - len(failed)}/{statements} compiled"
          + (f"; not compiled: {', '.join(failed)}" if failed else ""))
    successful, base = (run["run"] if run else "none" for run in runs)
    if report.unfinished:
        print("NOT FINISHED (time limit): " + ", ".join(report.unfinished))
        print("PARTIAL: the counts above are not complete")
    print(f"summary: findings={report.findings} tables_read={report.read} not_finished={len(report.unfinished)}"
          f" expected_tables={len(expected_tables & report.tables_done)}/{len(expected_tables)}"
          f" expected_columns={len(expected_columns & report.columns_done)}/{len(expected_columns)}"
          f" compressed={compressed} successful_run={successful} validation_base_run={base} seconds={time.monotonic() - began:.1f}"
          f" longest_statement={report.longest:.2f}s ({report.slowest}) sqlite={sqlite3.sqlite_version}")
    return 2 if report.unfinished else 1 if report.findings else 0


def _say(text):
    """One fixed line on stderr. A failure to write it must not raise: a traceback would quote the first error."""
    with contextlib.suppress(Exception):
        print(text, file=sys.stderr, flush=True)


def _partial():
    """An error ended the run: what was counted before it is not the whole. Said on stdout, where the counts are."""
    with contextlib.suppress(Exception):
        print("PARTIAL: the run ended on an error; any counts above are not complete", flush=True)


def _stopped(signum, frame):
    """SIGINT or SIGTERM: leave at once. An exception raised here could be swallowed inside an SQLite callback."""
    with contextlib.suppress(Exception):
        sys.stdout.flush()
    with contextlib.suppress(OSError):
        os.write(1, b"PARTIAL: the run ended on an error; any counts above are not complete\n")
    with contextlib.suppress(OSError):
        os.write(2, b"error: stopped before the end; any counts above are partial\n")
    os._exit(2)


def main(argv=None):
    """Exit 2 for anything unexpected. Only the type of an error is shown: its text can quote what is stored."""
    try:
        return _run(argv)
    except KeyboardInterrupt:
        _partial()
        _say("error: stopped before the end; any counts above are partial")
        return 2
    except Exception as exc:
        _partial()
        _say(f"error: {type(exc).__name__}")
        return 2


def _run(argv):
    parser = argparse.ArgumentParser(description="Count stored texts that hold U+0000. Read-only.")
    parser.add_argument("database")
    parser.add_argument("--chunks", dest="compressed", action="store_const", const="chunks", default="none",
                        help="also look inside the compressed chunk texts")
    parser.add_argument("--compressed", dest="compressed", action="store_const", const="all",
                        help="also look inside every compressed column")
    parser.add_argument("--at-rest", action="store_true", help="the file is a copy nobody writes: no lock, no other file")
    parser.add_argument("--limit-seconds", type=float, default=600)
    args = parser.parse_args(argv)
    if not Path(args.database).is_file():
        print("error: no such file")
        return 2
    if args.at_rest and any(Path(args.database + suffix).exists() for suffix in SIBLINGS):
        print("error: --at-rest is for a copy: a -wal, -shm or -journal file stands beside this one")
        return 2
    conn = None
    try:
        conn = open_database(args.database, args.at_rest)
        return count(conn, compressed=args.compressed, limit=args.limit_seconds)
    except sqlite3.Error as exc:  # the name alone: a message may quote the file
        print(f"error: {type(exc).__name__} {getattr(exc, 'sqlite_errorname', '')}".rstrip())
        _partial()
        return 2
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    signal.signal(signal.SIGINT, _stopped)
    signal.signal(signal.SIGTERM, _stopped)
    sys.exit(main())
