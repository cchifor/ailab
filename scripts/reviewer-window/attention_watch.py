"""Track reviewer skips across polls and restarts. Accounting only changes the local ledger."""
import argparse
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from window_api import HOSTS, reviewer

SCHEMA = """
CREATE TABLE incidents (
    id INTEGER PRIMARY KEY, host TEXT, pr TEXT, head TEXT, state TEXT, reason TEXT,
    first_seen TEXT DEFAULT CURRENT_TIMESTAMP, last_seen TEXT DEFAULT CURRENT_TIMESTAMP,
    accounted TEXT, note TEXT
)
"""


def record(db, host, candidate):
    state = candidate["state"]
    if not isinstance(state, str):
        raise ValueError("invalid candidate")
    if state not in ("error", "forge-error", "ambiguous", "exhausted", "fenced"):
        return None
    detail = candidate.get("detail")
    if not isinstance(detail, str):
        detail = "unknown detail"
    missing = "missing reviews page" in detail.lower()
    pr = f"{candidate['repo']}#{candidate['number']}"
    reason = "#39 missing reviews page" if missing else detail
    fields = (host, pr, candidate.get("head") or "", state, reason)
    prior = db.execute("""SELECT id FROM incidents WHERE host=? AND pr=? AND head=? AND state=?
                          AND reason=? AND accounted IS NULL""", fields).fetchone()
    if prior:
        db.execute("UPDATE incidents SET last_seen=CURRENT_TIMESTAMP WHERE id=?", (prior[0],))
    else:
        db.execute("INSERT INTO incidents(host,pr,head,state,reason) VALUES(?,?,?,?,?)", fields)
    return host, pr


def poll(db, account=None, note=None):
    seen = set()
    failed = False
    for host in HOSTS:
        # 0.3.0's attention filter omits forge-error. A pagination refusal
        # can take this path, so also inspect status.candidates every poll.
        for tool, field in (("reviewer_attention", "prs"), (None, "candidates")):
            try:
                rows = reviewer(host, tool)[field]
                if not isinstance(rows, list):
                    raise ValueError("invalid candidate list")
                for candidate in rows:
                    incident = record(db, host, candidate)
                    if incident:
                        seen.add(incident)
            except Exception as exc:
                print("ALERT unreadable", host, field, type(exc).__name__, flush=True)
                failed = True
            finally:
                db.commit()  # keep every finding even if the peer or next row fails
    if account is not None:
        row = db.execute("SELECT host,pr FROM incidents WHERE id=? AND accounted IS NULL", (account,)).fetchone()
        if not row or row in seen or failed or not note or not note.strip():
            print("REFUSED accounting: missing evidence, unknown ID, active incident or incomplete poll", flush=True)
            failed = True
        else:
            db.execute("UPDATE incidents SET accounted=CURRENT_TIMESTAMP,note=? WHERE id=?", (note, account))
            db.commit()
    pending = db.execute("SELECT * FROM incidents WHERE accounted IS NULL ORDER BY id")
    keys = [field[0] for field in pending.description]
    count = 0
    for row in pending:
        print("ALERT", json.dumps(dict(zip(keys, row))), flush=True)
        count += 1
    print(time.strftime("%FT%TZ", time.gmtime()), "unaccounted", count, "poll", "FAILED" if failed else "OK",
          flush=True)
    return 2 if failed else int(count > 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("--init", action="store_true", help="create a new ledger and exit without polling")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--account", type=int, metavar="ID", help="after confirmed recovery, implies --once")
    parser.add_argument("--note", help="resolution and evidence reference")
    args = parser.parse_args()
    if (args.account is None) != (args.note is None):
        parser.error("--account and --note go together")
    if args.init and (args.once or args.account is not None):
        parser.error("--init cannot be combined with polling or accounting")
    os.umask(0o077)
    try:
        if args.init:
            args.ledger.touch(exist_ok=False)
        uri = args.ledger.absolute().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if args.init:
                db.execute(SCHEMA)
                return 0
            db.execute("SELECT id FROM incidents WHERE accounted IS NULL LIMIT 0")
            while True:
                result = poll(db, args.account, args.note)
                if args.once or args.account is not None or result == 2:
                    return result
                time.sleep(5)
    except (OSError, sqlite3.Error) as exc:
        print("REFUSED ledger", args.ledger, exc, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
