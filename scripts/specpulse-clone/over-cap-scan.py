"""SOURCE pod only, read-only. Closes the 2026-12-14 scan's gap: clone.py's logical scan inflated each value only up
to 64 MiB, and 5 values in the installed clone inflate beyond that (validation_revisions.snapshot, runs 19-23).
For each: the source's own row must hold the SAME stored bytes (sha256 given, from the clone); then it is inflated
in full, with buffers overlapping by the longest needle, and searched for the source's credentials. The needles are
cmd_scan's, plus each key-file line on its own (a credential copied without the rest of its file).
Prints run ids, booleans, sizes and counts only: never a needle, never content."""
import hashlib
import os
import sqlite3
import sys
import zlib
from pathlib import Path

from specpulse.secrets import SecretStore

MIN_SECRET = 12
KEY_DIRS = (Path("/run/specpulse/keys"), Path("/mnt/github-token"))
want = dict(a.split(":") for a in sys.argv[1:])  # run_id:sha256
c = sqlite3.connect("file:/data/specpulse.db?mode=ro", uri=True, isolation_level=None)

values, labels, short, lines = [], {}, 0, {}


def add(label, v, strict=True):
    global short
    v = (v or "").strip()
    if not v:
        return
    if len(v) < MIN_SECRET:
        short += strict
        return
    values.append(v.encode())
    labels[label] = labels.get(label, 0) + 1


key, session = os.environ.get("SPECPULSE_SECRET_KEY"), os.environ.get("SPECPULSE_SESSION_SECRET")
(key and session) or sys.exit("REFUSE source key or session secret not in this environment")
add("secret-key-env", key)
add("session-secret", session)
add("session-secret-hex", session.encode().hex())
for v in SecretStore.from_env(c).values():
    add("db-secret", v)
files = [f for d in KEY_DIRS if d.is_dir() for f in sorted(d.glob("*")) if f.is_file() and f.suffix != ".toml"]
if Path("/data/api-key").is_file():
    files.append(Path("/data/api-key"))
for f in files:
    text = f.read_text(errors="replace")
    add("key-file", text)
    body = [x.strip() for x in text.splitlines() if x.strip()]
    lines[f.name] = len(body)
    if len(body) > 1:
        for x in body:
            if not x.startswith(("-----", "#")):
                add("key-file-line", x, strict=False)
short and sys.exit(f"REFUSE {short} credential value(s) shorter than {MIN_SECRET}")
(labels.get("db-secret", 0) >= 1 and labels.get("key-file", 0) >= 1) or sys.exit(f"REFUSE expected credentials: {labels}")
print("needles", labels, "| non-empty lines per key file", sorted(lines.values()))
over = max(len(x) for x in values) - 1

bad = 0
for rid, digest in sorted(want.items(), key=lambda kv: int(kv[0])):
    row = c.execute("select snapshot from validation_revisions where run_id = ?", (int(rid),)).fetchone()
    if not row or not isinstance(row[0], bytes):
        print(f"run {rid}: NOT FOUND in the source"); bad += 1; continue
    v = row[0]
    same = hashlib.sha256(v).hexdigest() == digest
    d, data, tail, size, hit = zlib.decompressobj(), v, b"", 0, False
    while not hit:
        out = d.decompress(data, 8 << 20)
        data = d.unconsumed_tail
        if not data:
            out += d.flush()
        size += len(out)
        buf = tail + out
        hit = any(x in buf for x in values)
        tail = buf[-over:] if over else b""
        if not data:
            break
    print(f"run {rid}: same stored bytes {same} | inflated {size} B, complete {d.eof} | credential present {hit}")
    bad += (not same) or (not d.eof) or hit
print("OVER-CAP SCAN", "OK" if not bad else f"FAIL ({bad})")
sys.exit(1 if bad else 0)
