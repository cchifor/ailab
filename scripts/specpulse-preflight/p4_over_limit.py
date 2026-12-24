"""Count the stored texts over the limits planned for the storage migration, in one SQLite file. It changes nothing.

    python -I - --at-rest DATABASE < p4_over_limit.py

Python's standard library only: the product's image has no `sqlite3` program. It prints counts and names of the schema,
never a value, a path, a row id or stored text. An error is shown by its type and SQLite's code only, never by its text.
Exit: 0 finished, nothing over a limit; 1 finished, something; 2 an error or not finished (the counts are partial). A
file that holds none of the expected tables is an error.

Run it on a COPY of a backup that no process has open, with `--at-rest`. That opens the file with `mode=ro` and
`immutable=1`: SQLite takes no lock and opens or creates no other file. It is refused when a `-wal`, `-shm` or `-journal`
file stands beside the database. Without `--at-rest` the file is opened with `mode=ro` only, for a running server's file;
each statement then holds a read mark, and the write-ahead log grows meanwhile. That form is not advised.

Output, one line for each column: table|column|limit in bytes|rows over it. Each table is read once for all of its
columns. A table or column that an older schema does not have is named with `absent`. The last line says how many of the
expected tables and columns were read, the time and the longest statement. `--limit-seconds` (default 1800) ends the run.
"""

import argparse
import contextlib
import os
import signal
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import quote

LIMITS = [
    ("ci_case_names", [("classname", 1200), ("name", 1200)]),
    ("ci_report_entries", [("path", 1200)]),
    ("chunk_signals", [("value", 1024), ("path", 1024)]),
    *((table, [("path", 1024)]) for table in (
        "file_index", "file_chunks", "snapshot_files", "run_churn", "run_commit_files", "spec_changes", "spec_docs",
        "test_declarations", "test_inventory_files", "quality_file_facts", "quality_line_facts")),
    ("requirements", [("doc_path", 1024)]),
    ("requirement_versions", [("req_key", 1100)]),
    ("ci_runs", [("workflow_key", 1024), ("branch", 512)]),
    ("ci_workflows", [("workflow_key", 1024)]),
    ("agent_calls", [("served_model", 256), ("stop_reason", 128)]),
    *((table, [("branch", 512)]) for table in ("ci_ingest", "ci_ingest_gaps", "ci_newest")),
    ("users", [("username", 255), ("username", 2600)]),
]  # fmt: skip
SIBLINGS = ("-wal", "-shm", "-journal")


def _authorize(action, first, second, database, source):
    allowed = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION)
    if action in allowed or (action == sqlite3.SQLITE_PRAGMA and first == "table_info"):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def open_database(path, at_rest):
    uri = "file:" + quote(Path(path).resolve().as_posix()) + "?mode=ro" + ("&immutable=1" if at_rest else "")
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    conn.execute("PRAGMA query_only=ON")
    conn.set_authorizer(_authorize)
    return conn


def count(conn, limit):
    began = time.monotonic()
    ends = began + limit
    expected_tables = {table for table, _ in LIMITS}
    expected_columns = {(table, column) for table, columns in LIMITS for column, _ in columns}
    if not any(conn.execute(f"PRAGMA table_info({table})").fetchall() for table in expected_tables):
        print("error: none of the expected tables is in this file")
        return 2
    tables_read, columns_read = set(), set()
    conn.set_progress_handler(lambda: time.monotonic() > ends, 20000)
    over, longest, slowest, unfinished = 0, 0.0, "none", []
    for table, columns in LIMITS:
        start = time.monotonic()
        if start > ends:  # the progress handler alone lets every small table be counted in full
            unfinished.append(table)
            continue
        try:
            present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            asked = [(c, n) for c, n in columns if c in present]
            for column, n in columns:
                if column not in present:
                    print(f"{table}|{column}|{n}|absent", flush=True)
            if not asked:
                continue
            sums = ", ".join(f"coalesce(sum(length(CAST({c} AS BLOB))>{n}),0)" for c, n in asked)
            found = conn.execute(f"SELECT {sums} FROM {table}").fetchone()
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorname", "") != "SQLITE_INTERRUPT":
                raise
            unfinished.append(table)
            continue
        tables_read.add(table)
        columns_read.update((table, column) for column, _ in asked)
        spent = time.monotonic() - start
        if spent > longest:
            longest, slowest = spent, table
        for (column, n), rows in zip(asked, found, strict=True):
            print(f"{table}|{column}|{n}|{rows}", flush=True)
            over += bool(rows)
    if unfinished:
        print("NOT FINISHED (time limit): " + ", ".join(unfinished))
        print("PARTIAL: the counts above are not complete")
    print(f"summary: columns_over={over} not_finished={len(unfinished)}"
          f" expected_tables={len(tables_read)}/{len(expected_tables)}"
          f" expected_columns={len(columns_read)}/{len(expected_columns)} seconds={time.monotonic() - began:.1f}"
          f" longest_statement={longest:.1f}s ({slowest}) sqlite={sqlite3.sqlite_version}")
    return 2 if unfinished else int(over > 0)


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
    parser = argparse.ArgumentParser(description="Count stored texts over the limits. Read-only, counts only.")
    parser.add_argument("database")
    parser.add_argument("--at-rest", action="store_true", help="the file is a copy that nobody has open")
    parser.add_argument("--limit-seconds", type=float, default=1800)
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
        return count(conn, args.limit_seconds)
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
