"""TARGET side, read-only. The values in the installed clone that inflate beyond 64 MiB: table, column, rowid, the
sha256 of the STORED (compressed) bytes, the inflated size. Ids and digests only; prints no content."""
import hashlib
import sqlite3
import sys
import zlib

DB = sys.argv[1]
CAP = 64 << 20
qi = lambda s: '"' + s.replace('"', '""') + '"'
c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
tables = [r[0] for r in c.execute("select name from sqlite_master where type = 'table' order by name")
          if not r[0].startswith("sqlite_") and r[0] != "chunk_fts" and not r[0].startswith("chunk_fts_")]


def inflated(v):
    d, total, data = zlib.decompressobj(), 0, v
    while True:
        total += len(d.decompress(data, 8 << 20))
        data = d.unconsumed_tail
        if not data:
            return total + len(d.flush())


for t in tables:
    info = list(c.execute(f"pragma table_info({qi(t)})"))
    cols = [r[1] for r in info]
    pk = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5] > 0]  # WITHOUT ROWID tables have no rowid
    key = "rowid" if not pk else " || '|' || ".join(f"cast({qi(x)} as text)" for x in pk)
    try:
        rows = c.execute(f"select {key}, {','.join(qi(x) for x in cols)} from {qi(t)}")
    except sqlite3.OperationalError:
        key = " || '|' || ".join(f"cast({qi(x)} as text)" for x in pk)
        rows = c.execute(f"select {key}, {','.join(qi(x) for x in cols)} from {qi(t)}")
    for row in rows:
        for col, v in zip(cols, row[1:]):
            if not isinstance(v, bytes) or len(v) <= 2:
                continue
            try:
                n = inflated(v)
            except zlib.error:
                continue
            if n > CAP:
                print(t, col, ",".join(pk) or "rowid", row[0], hashlib.sha256(v).hexdigest(), n)
