"""Try the passphrase on STDIN against /out/escrow-identity.age. Prints only MATCH / NO MATCH: never the value, its length
or its shape (transcripts and logs keep whatever is printed)."""
import sys
from pyrage import passphrase as pp

pw = sys.stdin.buffer.read().decode("utf-8").rstrip("\r\n")
blob = open("/out/escrow-identity.age", "rb").read()
for label, cand in (("as-is", pw), ("trimmed", pw.strip())):
    try:
        pp.decrypt(blob, cand)
        print(f"{label}: MATCH - this unlocks the escrow identity")
        sys.exit(0)
    except Exception:
        print(f"{label}: NO MATCH")
sys.exit(1)
