"""Create or verify the owner-escrow age identity, protected by the owner's passphrase (read from STDIN, never printed).

Modes:
  create  -> writes /out/escrow-identity.age (an age passphrase/scrypt file holding an X25519 identity) and
             /out/escrow-recipient.txt (public). Refuses to overwrite.
  verify  -> decrypts /out/escrow-identity.age with the passphrase on STDIN, checks that the identity parses and matches
             the recorded recipient, and round-trips a test message. Writes nothing.
Prints only the PUBLIC recipient, the file size and sha256, or a refusal. Never anything about the passphrase: no length,
no shape (transcripts and logs keep whatever is printed).
The passphrase must be printable ASCII: the age CLI on a recovery machine, and a Windows shell feeding the clipboard,
must produce exactly the same bytes.
"""
import hashlib, math, os, sys
import pyrage
from pyrage import passphrase as pp, x25519

os.umask(0o077)


def refuse(msg):
    sys.exit(f"REFUSED: {msg}")


def need(cond, msg):
    if not cond:
        sys.exit(f"FAILED: {msg}")


mode = sys.argv[1] if len(sys.argv) > 1 else ""
if mode not in ("create", "verify"):
    refuse("usage: mk-escrow.py create|verify")
pw = sys.stdin.buffer.read().decode("utf-8", "replace").rstrip("\r\n")
if not pw or "\n" in pw or "\r" in pw:
    refuse("stdin must hold exactly one non-empty line")
if not all(32 <= ord(c) < 127 for c in pw):
    refuse("the passphrase must be printable ASCII only")
if pw != pw.strip():
    refuse("the passphrase starts or ends with whitespace (a copy/paste artefact?)")
classes = [any(c.islower() for c in pw), any(c.isupper() for c in pw), any(c.isdigit() for c in pw),
           any(not c.isalnum() for c in pw)]
pool = 26 * classes[0] + 26 * classes[1] + 10 * classes[2] + 33 * classes[3]
if len(pw) < int(os.environ.get("ESCROW_MIN_LEN", "14")):
    refuse("the passphrase is too short")
if len(pw) * math.log2(max(pool, 2)) < 64 and len(pw.split()) < 5:
    refuse("the passphrase looks too weak (use 5+ random words, or 14+ characters mixing classes)")

OUT = os.environ.get("ESCROW_OUT", "/out")
IDF, RCF = f"{OUT}/escrow-identity.age", f"{OUT}/escrow-recipient.txt"
if mode == "create":
    if os.path.exists(IDF) or os.path.exists(RCF):
        refuse("escrow files already exist in /out")
    ident = x25519.Identity.generate()
    secret = str(ident).encode()
    recip = str(ident.to_public())
    blob = pp.encrypt(secret, pw)
    back = pp.decrypt(blob, pw)  # verify in memory before writing
    need(back == secret, "in-memory round trip failed")
    need(str(x25519.Identity.from_str(back.decode()).to_public()) == recip, "derived recipient differs")
    probe = os.urandom(64)
    need(pyrage.decrypt(pyrage.encrypt(probe, [x25519.Recipient.from_str(recip)]), [ident]) == probe,
         "probe round trip failed")
    with open(IDF, "xb") as f:
        f.write(blob)
    with open(RCF, "x") as f:
        f.write(recip + "\n")
    need(open(IDF, "rb").read() == blob, "written identity differs from memory")
    del secret, back, ident
else:
    blob = open(IDF, "rb").read()
    recip = open(RCF).read().strip()
    try:
        back = pp.decrypt(blob, pw)
    except Exception:
        sys.exit("FAILED: the passphrase does not unlock escrow-identity.age")
    ident = x25519.Identity.from_str(back.decode())
    need(str(ident.to_public()) == recip, "escrow-identity.age does not match escrow-recipient.txt")
    probe = os.urandom(64)
    need(pyrage.decrypt(pyrage.encrypt(probe, [x25519.Recipient.from_str(recip)]), [ident]) == probe,
         "probe round trip failed")
    del back, ident
del pw
print(f"{mode}: OK recipient={recip}")
print(f"identity file: {len(blob)} bytes sha256={hashlib.sha256(blob).hexdigest()}")
