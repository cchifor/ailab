"""Try the passphrase on STDIN against ESCROW_DIR/escrow-identity.age. Prints only MATCH or NO MATCH (or a refusal from
the shared input check): never the value, its length or its shape. Exit 0 on MATCH, 1 otherwise."""
import os, sys

sys.path.insert(0, "/tools")
from pyrage import passphrase as pp  # noqa: E402
from escrow_common import read_passphrase  # noqa: E402

pw = read_passphrase()
blob = open(os.environ.get("ESCROW_OUT", "/out") + "/escrow-identity.age", "rb").read()
try:
    pp.decrypt(blob, pw)
except Exception:
    print("NO MATCH")
    sys.exit(1)
print("MATCH - this unlocks the escrow identity")
