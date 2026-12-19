"""Create or verify the owner-escrow age identity, protected by the owner's passphrase (read from STDIN, never printed).

Modes:
  create  -> writes ESCROW_DIR/escrow-identity.age (an age passphrase/scrypt file holding an X25519 identity) and
             ESCROW_DIR/escrow-recipient.txt (public). Refuses to overwrite, and refuses a short or weak passphrase.
  verify  -> decrypts escrow-identity.age with the passphrase on STDIN, checks that the identity parses and matches
             the recorded recipient, and round-trips a test message. Writes nothing.
Prints only the PUBLIC recipient, the file size and sha256, or a refusal. Never anything about the passphrase: no length,
no shape (transcripts and logs keep whatever is printed). The passphrase must be printable ASCII (escrow_common).
"""
import hashlib, math, os, sys

sys.path.insert(0, "/tools")
import pyrage  # noqa: E402
from pyrage import passphrase as pp, x25519  # noqa: E402
from escrow_common import fail, read_identity_blob, read_passphrase, refuse  # noqa: E402

os.umask(0o077)
mode = sys.argv[1] if len(sys.argv) > 1 else ""
if mode not in ("create", "verify"):
    refuse("usage: mk-escrow.py create|verify")
pw = read_passphrase()
OUT = os.environ.get("ESCROW_OUT", "/out")
IDF, RCF = f"{OUT}/escrow-identity.age", f"{OUT}/escrow-recipient.txt"


def probe_ok(ident, recip):
    p = os.urandom(64)
    return pyrage.decrypt(pyrage.encrypt(p, [x25519.Recipient.from_str(recip)]), [ident]) == p


if mode == "create":
    classes = [any(c.islower() for c in pw), any(c.isupper() for c in pw), any(c.isdigit() for c in pw),
               any(not c.isalnum() for c in pw)]
    pool = 26 * classes[0] + 26 * classes[1] + 10 * classes[2] + 33 * classes[3]
    if len(pw) < int(os.environ.get("ESCROW_MIN_LEN", "14")):
        refuse("the passphrase is too short")
    if len(pw) * math.log2(max(pool, 2)) < 64 and len(pw.split()) < 5:
        refuse("the passphrase looks too weak (use 5+ random words, or 14+ characters mixing classes)")
    if os.path.exists(IDF) or os.path.exists(RCF):
        refuse("escrow files already exist in ESCROW_DIR")
    ident = x25519.Identity.generate()
    secret = str(ident).encode()
    recip = str(ident.to_public())
    blob = pp.encrypt(secret, pw)
    back = pp.decrypt(blob, pw)  # verify in memory before writing
    if back != secret or str(x25519.Identity.from_str(back.decode()).to_public()) != recip:
        fail("in-memory round trip failed")
    if not probe_ok(ident, recip):
        fail("probe round trip failed")
    with open(IDF, "xb") as f:
        f.write(blob)
    with open(RCF, "x") as f:
        f.write(recip + "\n")
    if open(IDF, "rb").read() != blob:
        fail("written identity differs from memory")
    del secret, back, ident
else:
    blob = read_identity_blob(IDF)
    recip = open(RCF).read().strip()
    try:
        back = pp.decrypt(blob, pw)
    except Exception:
        fail("the passphrase does not unlock escrow-identity.age")
    ident = x25519.Identity.from_str(back.decode())
    if str(ident.to_public()) != recip:
        fail("escrow-identity.age does not match escrow-recipient.txt")
    if not probe_ok(ident, recip):
        fail("probe round trip failed")
    del back, ident
del pw
print(f"{mode}: OK recipient={recip}")
print(f"identity file: {len(blob)} bytes sha256={hashlib.sha256(blob).hexdigest()}")
