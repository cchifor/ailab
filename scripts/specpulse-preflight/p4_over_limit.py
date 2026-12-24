"""Count the stored values that the limits planned for the storage migration would touch, in one SQLite file. It changes
nothing.

    python -I - --at-rest DATABASE < p4_over_limit.py

Python's standard library only: the product's image has no `sqlite3` program. It prints counts and names of the schema,
never a value, a path, a row id or stored text. An error is shown by its type and SQLite's code only, never by its text.
Exit: 0 finished, every count 0; 1 finished, a count over 0; 2 an error, a count not finished, or a count that could not
be taken because a table or column is missing or a stored value cannot be read. A file that holds none of the expected
tables is an error.

Run it on a COPY of a backup that no process has open, with `--at-rest`. That opens the file with `mode=ro` and
`immutable=1`: SQLite takes no lock and opens or creates no other file. It is refused when a `-wal`, `-shm` or `-journal`
file stands beside the database. Without `--at-rest` the file is opened with `mode=ro` only, for a running server's file;
each statement then holds a read mark, and the write-ahead log grows meanwhile. That form is not advised.

Output, one line for each count: table|column|what is counted|number. What is counted, and where:

  a number             values longer than that many bytes:
                         1200  ci_case_names.classname, .name; ci_report_entries.path
                         1024  chunk_signals.value, .path; `path` of file_index, file_chunks, snapshot_files, run_churn,
                               run_commit_files, spec_changes, spec_docs, test_declarations, test_inventory_files,
                               quality_file_facts, quality_line_facts; requirements.doc_path; `workflow_key` of ci_runs
                               and ci_workflows
                         1100  requirement_versions.req_key; run_feature_sets.key
                          512  `branch` of ci_runs, ci_ingest, ci_ingest_gaps, ci_newest
                          256  agent_calls.served_model;  128  agent_calls.stop_reason
                          201  `repository` of ci_ingest, ci_ingest_gaps, ci_runs, ci_workflows, ci_artifacts,
                               ci_report_entries, ci_newest, test_result_sets
                          255 and 2600  users.username
  N once U+0000 ...    in each column above: values of at most N bytes that pass N when each U+0000 (1 byte) is written
                       as U+FFFD (3 bytes)
  1000 characters      values longer than 1,000 characters: ci_case_names.classname, .name; ci_report_entries.path
  exactly ...          rows with a text of exactly 1,000 characters, which today's reader may have cut: ci_case_names
                       (classname or name, one count of rows); ci_report_entries.path
  holds [redacted]     rows with the redaction's marker: the same two, counted the same way
  groups ...           ci_report_entries: groups of entries of one artifact whose paths are equal in their first 1,000
                       characters
  not ...              times that are neither empty nor of the form YYYY-MM-DDTHH:MM:SSZ: ci_runs.created_at,
                       .updated_at; ci_artifacts.created_at; ci_newest.created_at; ci_ingest.cursor;
                       ci_ingest_gaps.created_from, .created_to
  settings             the stored sources (settings.json): names in `branches` and `impl_branch` over 512 bytes; owner and
                       repository name of `spec_repo_url` and `impl_repo_url` over 100 characters. The branch and pin of a
                       feature set are not looked at

Characters are Python's (code points, a U+0000 included); SQLite's `length` stops at U+0000. Each table is read once,
and `ci_report_entries` a second time for its groups: only paths of 1,000 bytes or more, or holding U+0000 or U+FFFD, can
be in one, and they are sorted in memory (`temp_store`), so no temporary file is written. A count that was not taken is
printed with `absent` (no table or column), `unreadable` (the stored sources, or a repository URL the product would not
accept) or `failed` (its statement), is named in a `NOT LOOKED` line and makes the exit 2: a 0 always means looked. The
other tables are still counted. The stored sources are read into memory and never printed. The last line says how many of the expected tables and columns were read, the time and the
longest table. `--limit-seconds` (default 1800) ends the run.
"""

import argparse
import contextlib
import json
import os
import re
import signal
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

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
    ("run_feature_sets", [("key", 1100)]),
    # Owner and name of 100 characters each, and the "/" between them.
    *((table, [("repository", 201)]) for table in (
        "ci_ingest", "ci_ingest_gaps", "ci_runs", "ci_workflows", "ci_artifacts", "ci_report_entries", "ci_newest",
        "test_result_sets")),
]  # fmt: skip
CHARACTERS = 1000
NAMES = {"ci_case_names": ("classname", "name"), "ci_report_entries": ("path",)}
TIMES = {
    "ci_runs": ("created_at", "updated_at"), "ci_artifacts": ("created_at",), "ci_newest": ("created_at",),
    "ci_ingest": ("cursor",), "ci_ingest_gaps": ("created_from", "created_to"),
}  # fmt: skip
TIME_FORM = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z"
SETTINGS = (("sources.branches,sources.impl_branch", "512"), ("sources repository owner", "100 characters"),
            ("sources repository name", "100 characters"))


def _bytes(column):
    return f"CAST({column} AS BLOB)"


def _checks():
    """For each table its counts: (column as printed, what, the columns it needs, how). `how` is a condition on a row,
    a whole statement (it begins with SELECT), or None for the stored sources."""
    found = {}

    def add(table, column, what, how, *needs):
        found.setdefault(table, []).append((column, what, needs or (column,), how))

    for table, columns in LIMITS:
        for column, n in columns:
            add(table, column, str(n), f"length({_bytes(column)})>{n}")
    for table, columns in LIMITS:
        for column, n in columns:
            value = _bytes(column)
            add(table, column, f"{n} once U+0000 is U+FFFD",
                f"CASE WHEN length({value})<={n} AND instr({value},X'00')>0 THEN length({value})+2*nuls({value})>{n} ELSE 0 END")
    for table, columns in NAMES.items():
        for column in columns:
            value = _bytes(column)  # a text of fewer bytes than that cannot have that many characters
            add(table, column, f"{CHARACTERS} characters",
                f"CASE WHEN length({value})>{CHARACTERS} THEN characters({value})>{CHARACTERS} ELSE 0 END")
    for table, columns in NAMES.items():
        add(table, ",".join(columns), f"exactly {CHARACTERS} characters", " OR ".join(
            f"CASE WHEN length({_bytes(c)})>={CHARACTERS} THEN characters({_bytes(c)})={CHARACTERS} ELSE 0 END"
            for c in columns), *columns)
        add(table, ",".join(columns), "holds [redacted]",
            " OR ".join(f"instr({_bytes(c)},CAST('[redacted]' AS BLOB))>0" for c in columns), *columns)
    add("ci_report_entries", "path", f"groups equal in the first {CHARACTERS} characters",
        # The table's key forbids two equal paths of one artifact, so only a path that head() changes, or one equal to
        # such a result (1,000 characters, or a U+FFFD), can be in a group.
        "SELECT count(*) FROM (SELECT 1 FROM ci_report_entries"
        f" WHERE length({_bytes('path')})>={CHARACTERS} OR instr({_bytes('path')},X'00')>0"
        f" OR instr({_bytes('path')},X'EFBFBD')>0 GROUP BY repository, artifact_id,"
        f" CASE WHEN length({_bytes('path')})>{CHARACTERS} OR instr({_bytes('path')},X'00')>0"
        f" THEN head({_bytes('path')}) ELSE {_bytes('path')} END HAVING count(*)>1)", "repository", "artifact_id", "path")
    for table, columns in TIMES.items():
        for column in columns:
            value = _bytes(column)  # GLOB stops at U+0000: the length says that nothing follows
            add(table, column, "not YYYY-MM-DDTHH:MM:SSZ",
                f"length({value})>0 AND NOT (length({value})=20 AND {column} GLOB '{TIME_FORM}')")
    for column, what in SETTINGS:
        add("settings", column, what, None, "class", "json")
    return found


CHECKS = _checks()
SIBLINGS = ("-wal", "-shm", "-journal")
SEGMENT = re.compile(r"[A-Za-z0-9._-]+")


def _authorize(action, first, second, database, source):
    allowed = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION)
    if action in allowed or (action == sqlite3.SQLITE_PRAGMA and first == "table_info"):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _text(data):
    return data.decode("utf-8", "surrogateescape")


def _head(data):
    """The first characters of a stored path as the migration would cut it: U+0000 replaced first."""
    return _text(data).replace("\0", "\ufffd")[:CHARACTERS].encode("utf-8", "surrogateescape")


def owner_and_name(url):
    """The owner and name of a repository URL, in the forms the product accepts (`gitio/urlpolicy.py`; the allowed hosts
    apart). Raises ValueError for any other: no `repository` value can be told from it."""
    text = url.strip()
    if text.lower().startswith("https://") and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in text):
        parts = urlsplit(text)
        if parts.hostname and "@" not in parts.netloc and parts.port in (None, 443) and "?" not in text and "#" not in text:
            segments = parts.path.strip("/").split("/")
            if len(segments) == 2:
                found = segments[0], segments[1].removesuffix(".git")
                if all(SEGMENT.fullmatch(s) and s not in (".", "..") for s in found):
                    return found
    raise ValueError("not a repository URL")


def long_settings(stored):
    """The numbers of `SETTINGS`, by label, in the stored sources (one JSON text, or none: the defaults, which are
    short). The owner and name numbers are None when a URL gives neither. Raises ValueError, KeyError, TypeError or
    AttributeError when the text is not what the product writes."""
    branches = owners = names = 0
    unread = False
    for data in stored:
        sources = json.loads(_text(data))
        for branch in [b["name"] for b in sources["branches"]] + [sources["impl_branch"]]:
            branches += len(branch.encode("utf-8", "surrogatepass")) > 512
        for url in (sources["spec_repo_url"], sources["impl_repo_url"]):
            if not url.strip():
                continue
            try:
                owner, name = owner_and_name(url)
            except ValueError:
                unread = True
                continue
            owners += len(owner) > 100
            names += len(name) > 100
    return dict(zip(SETTINGS, (branches, None if unread else owners, None if unread else names), strict=True))


def open_database(path, at_rest):
    uri = "file:" + quote(Path(path).resolve().as_posix()) + "?mode=ro" + ("&immutable=1" if at_rest else "")
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    for name, function in (("nuls", lambda data: data.count(0)), ("characters", lambda data: len(_text(data))),
                           ("head", _head)):
        conn.create_function(name, 1, function, deterministic=True)
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA temp_store=MEMORY")  # the sort of the groups writes no file
    conn.set_authorizer(_authorize)
    return conn


def _attempt(work):
    """What `work` returns, or "failed" with the error's type and code: one statement that fails must not lose the other
    counts. An interruption is passed on."""
    try:
        return work()
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorname", "")
        if code == "SQLITE_INTERRUPT":
            raise
        return f"failed: {type(exc).__name__} {code}".rstrip()


def _stored(conn):
    """The numbers of the stored sources by label; "unreadable" where they cannot be told."""
    rows = conn.execute("SELECT CAST(json AS BLOB) FROM settings WHERE class='sources'").fetchall()
    try:
        numbers = long_settings([row[0] for row in rows])
    except (ValueError, KeyError, TypeError, AttributeError):  # never its text: it quotes the settings
        numbers = dict.fromkeys(SETTINGS)
    return {label: "unreadable" if number is None else number for label, number in numbers.items()}


def _look(conn, table, checks):
    """The number of each count, in their order; a text that says why for one that was not taken."""
    conditions = [how for *_, how in checks if how is not None and not how.startswith("SELECT")]
    sums = None
    if conditions:
        statement = f"SELECT {', '.join(f'coalesce(sum({c}),0)' for c in conditions)} FROM {table}"
        sums = _attempt(lambda: conn.execute(statement).fetchone())
        if not isinstance(sums, str):
            sums = iter(sums)
    stored = None
    numbers = []
    for column, what, _, how in checks:
        if how is None:
            if stored is None:
                stored = _attempt(lambda: _stored(conn))
            numbers.append(stored if isinstance(stored, str) else stored[column, what])
        elif how.startswith("SELECT"):
            numbers.append(_attempt(lambda how=how: conn.execute(how).fetchone()[0]))
        else:
            numbers.append(sums if isinstance(sums, str) else next(sums))
    return numbers


def count(conn, limit):
    began = time.monotonic()
    ends = began + limit
    expected_columns = {(table, c) for table, checks in CHECKS.items() for _, _, needs, _ in checks for c in needs}
    if not any(conn.execute(f"PRAGMA table_info({table})").fetchall() for table in CHECKS):
        print("error: none of the expected tables is in this file")
        return 2
    tables_read, columns_read = set(), set()
    conn.set_progress_handler(lambda: time.monotonic() > ends, 20000)
    over, longest, slowest, unfinished, missing = 0, 0.0, "none", [], []
    for table, checks in CHECKS.items():
        start = time.monotonic()
        if start > ends:  # the progress handler alone lets every small table be counted in full
            unfinished.append(table)
            continue
        try:
            present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            asked = [check for check in checks if set(check[2]) <= present]
            for column, what, needs, _ in checks:
                if not set(needs) <= present:
                    print(f"{table}|{column}|{what}|absent", flush=True)
                    for name in [f"{table}.{c}" for c in needs if c not in present] if present else [table]:
                        if name not in missing:
                            missing.append(name)
            if not asked:
                continue
            numbers = _look(conn, table, asked)
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorname", "")
            if code != "SQLITE_INTERRUPT":
                missing.append(f"{table} (failed: {type(exc).__name__} {code})")
                continue
            unfinished.append(table)
            continue
        tables_read.add(table)
        spent = time.monotonic() - start
        if spent > longest:
            longest, slowest = spent, table
        for (column, what, needs, _), rows in zip(asked, numbers, strict=True):
            if isinstance(rows, str):
                print(f"{table}|{column}|{what}|{rows.split(':')[0]}", flush=True)
                if f"{table} ({rows})" not in missing:
                    missing.append(f"{table} ({rows})")
                continue
            columns_read.update((table, c) for c in needs)
            print(f"{table}|{column}|{what}|{rows}", flush=True)
            over += bool(rows)
    if missing:
        print("NOT LOOKED (missing, unreadable or failed): " + ", ".join(missing))
    if unfinished:
        print("NOT FINISHED (time limit): " + ", ".join(unfinished))
    if missing or unfinished:
        print("PARTIAL: the counts above are not complete")
    print(f"summary: counts_over={over} not_finished={len(unfinished)} not_looked={len(missing)}"
          f" expected_tables={len(tables_read)}/{len(CHECKS)}"
          f" expected_columns={len(columns_read)}/{len(expected_columns)} seconds={time.monotonic() - began:.1f}"
          f" longest_table={longest:.1f}s ({slowest}) sqlite={sqlite3.sqlite_version}")
    return 2 if unfinished or missing else int(over > 0)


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
    parser = argparse.ArgumentParser(description="Count stored values the planned limits would touch. Read-only, counts only.")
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
