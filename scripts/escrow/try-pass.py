"""Try the passphrase on STDIN against ESCROW_DIR/escrow-identity.age. Never prints the value, its length or its shape.

Results (exit 0 on MATCH, 1 otherwise; read the text):
  MATCH         the passphrase unlocks the identity.
  NO MATCH      the passphrase did not unwrap the identity's file key, and the identity's sha256 equals the recorded one
                (scripts/escrow/identity.sha256), so the file is intact and the passphrase is wrong.
  NO MATCH, UNCONFIRMED  the same error, but no recorded digest to compare with (ESCROW_REPO_IDENTITY_SHA256 set
                empty, during a re-key). age gives the SAME error for a damaged key line, so this is not proof.
  FAILED        the identity differs from the recorded digest, or the passphrase unwrapped the key but the rest of the
                file is damaged (age reports the header MAC or the payload).
  REFUSED       the shared passphrase input check.
The error texts are pyrage 1.4.0's (requirements.txt pins it; selftest.py checks every branch)."""
import hashlib, os, sys

sys.path.insert(0, "/tools")
from pyrage import passphrase as pp  # noqa: E402
from escrow_common import fail, read_identity_blob, read_passphrase  # noqa: E402

blob = read_identity_blob(os.environ.get("ESCROW_OUT", "/out") + "/escrow-identity.age")
digest = hashlib.sha256(blob).hexdigest()
ref = os.environ.get("ESCROW_REPO_IDENTITY_SHA256", "/tools/identity.sha256")
expected = None
if ref:
    try:
        expected = open(ref, encoding="ascii").read().split()[0].lower()
    except (OSError, IndexError, UnicodeDecodeError):
        fail(f"cannot read the recorded identity digest {ref} (set ESCROW_REPO_IDENTITY_SHA256= empty only during a re-key)")
    if expected != digest:
        fail(f"the identity's sha256 {digest} is not the recorded one in {ref}: the file is damaged or a different identity")
pw = read_passphrase()
try:
    pp.decrypt(blob, pw)
except Exception as e:  # noqa: BLE001 - classified below, never echoed beyond the fixed library text
    if str(e) == "Decryption failed":  # the passphrase did not unwrap the file key
        if expected:
            print("NO MATCH")
        else:
            print(f"NO MATCH, UNCONFIRMED: a damaged key line gives the same error; compare sha256 {digest} with the recorded one")
        sys.exit(1)
    # "Header MAC is invalid" or "decryption error" come AFTER a successful unwrap (the passphrase was right); a header
    # parse error comes before it. Either way the file is damaged, and that is the finding.
    fail(f"the identity file is damaged ({type(e).__name__}: {e})")
print("MATCH - this unlocks the escrow identity")
