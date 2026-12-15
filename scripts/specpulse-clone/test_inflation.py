"""clone.py's full inflation (inflated_has, logical_hits) on synthetic data; ailab#2382 review.
Run in a python:3.12 container: python -I test_inflation.py <dir of clone.py>. Allocates about 100 MiB."""
import importlib.util
import os
import random
import sqlite3
import sys
import tempfile
import zlib

os.environ["CLONE_ROOT"] = tempfile.mkdtemp()
spec = importlib.util.spec_from_file_location("clone", os.path.join(sys.argv[1], "clone.py"))
clone = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clone)

needle = b"lrk_" + b"S" * 43
over = len(needle) - 1
rnd = random.Random(7)
filler = lambda n: bytes(rnd.getrandbits(8) for _ in range(n)) if n < 1 << 16 else b"x" * n

cases = {
    "early": (filler(1000) + needle + filler(1000), True),
    "past 64 MiB": (b"a" * (70 << 20) + needle + b"b" * 100, True),
    "across an 8 MiB boundary": (b"c" * ((8 << 20) - 10) + needle + b"d" * 100, True),
    "at the very end": (b"e" * (9 << 20) + needle, True),
    "absent, large": (b"f" * (80 << 20), False),
}
fails = 0
for name, (plain, want) in cases.items():
    got = clone.inflated_has(zlib.compress(plain), [needle], over)
    ok = got == want
    fails += not ok
    print(("PASS" if ok else "FAIL"), "inflated_has", name, got)

# not zlib, and zlib corrupted after the needle: still found in the output read so far
got = clone.inflated_has(b"\x00not zlib at all", [needle], over)
fails += got is not False
print("PASS" if got is False else "FAIL", "inflated_has not-zlib", got)
z = zlib.compress(needle + b"g" * (20 << 20))
got = clone.inflated_has(z[: len(z) // 2] + b"\xff" * 64 + z[len(z) // 2 + 64:], [needle], over)
print("note: corrupt-after-needle ->", got)

# logical_hits over a database: one hidden past 64 MiB, one plain text, one clean
path = os.path.join(tempfile.mkdtemp(), "t.db")
c = sqlite3.connect(path)
c.execute("create table t (id integer primary key, v)")
c.execute("insert into t (v) values (?)", (zlib.compress(b"h" * (66 << 20) + needle),))
c.execute("insert into t (v) values (?)", ("text " + needle.decode() + " text",))
c.execute("insert into t (v) values (?)", (zlib.compress(b"clean" * 1000),))
c.commit()
hits = clone.logical_hits(c, [needle])
fails += hits != 2
print("PASS" if hits == 2 else "FAIL", "logical_hits", hits)
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
