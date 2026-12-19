"""Create the owner-escrow age identity, protected by the owner's passphrase (read from STDIN, never printed).

Modes:
  create  -> writes /out/escrow-identity.age (age passphrase/scrypt file holding the X25519 identity) and
             /out/escrow-recipient.txt (public). Refuses to overwrite.
  verify  -> re-reads /out/escrow-identity.age, decrypts it with the passphrase from STDIN, checks that the identity
             parses, derives the recorded recipient, and round-trips a test message. Writes nothing.
Prints only: the PUBLIC recipient, file sizes and sha256, or a refusal. Never anything about the passphrase.
"""
import hashlib, math, os, sys
import pyrage
from pyrage import passphrase as pp, x25519

mode = sys.argv[1]
raw = sys.stdin.buffer.read().decode("utf-8")
pw = raw.rstrip("\r\n")
lines = [l for l in pw.split("\n") if l.strip()]
if len(lines) != 1 or "\n" in pw or "\r" in pw:
    sys.exit("REFUSED: stdin must hold exactly one non-empty line")
classes = {"lower": any(c.islower() for c in pw), "upper": any(c.isupper() for c in pw),
           "digit": any(c.isdigit() for c in pw), "other": any(not c.isalnum() for c in pw),
           "space": " " in pw, "non_ascii": any(ord(c) > 127 for c in pw)}
pool = 26 * classes["lower"] + 26 * classes["upper"] + 10 * classes["digit"] + 33 * classes["other"]
words = len(pw.split())
# Print nothing about the passphrase's length or shape: transcripts and logs keep it. Only refusals are reported.
if pw != pw.strip():
    sys.exit("REFUSED: the passphrase starts or ends with whitespace (a copy/paste artefact?)")
if len(pw) * math.log2(max(pool, 2)) < 64 and words < 5:
    sys.exit("REFUSED: the passphrase looks too weak (use 5+ random words or 14+ mixed characters)")
MIN = int(os.environ.get("ESCROW_MIN_LEN", "14"))
if len(pw) < MIN:
    sys.exit(f"REFUSED: passphrase shorter than {MIN} characters")

IDF, RCF = "/out/escrow-identity.age", "/out/escrow-recipient.txt"
if mode == "create":
    if os.path.exists(IDF) or os.path.exists(RCF):
        sys.exit("REFUSED: escrow files already exist")
    ident = x25519.Identity.generate()
    secret = str(ident).encode()
    recip = str(ident.to_public())
    blob = pp.encrypt(secret, pw)
    # verify in memory before writing
    back = pp.decrypt(blob, pw)
    assert back == secret, "in-memory round trip failed"
    assert str(x25519.Identity.from_str(back.decode()).to_public()) == recip
    probe = os.urandom(64)
    assert pyrage.decrypt(pyrage.encrypt(probe, [x25519.Recipient.from_str(recip)]), [ident]) == probe
    with open(IDF, "xb") as f:
        f.write(blob)
    with open(RCF, "x") as f:
        f.write(recip + "\n")
    del secret, back, ident
elif mode == "verify":
    blob = open(IDF, "rb").read()
    recip = open(RCF).read().strip()
    back = pp.decrypt(blob, pw)
    ident = x25519.Identity.from_str(back.decode())
    assert str(ident.to_public()) == recip, "recipient mismatch"
    probe = os.urandom(64)
    assert pyrage.decrypt(pyrage.encrypt(probe, [x25519.Recipient.from_str(recip)]), [ident]) == probe
    del back, ident
else:
    sys.exit("mode?")
print(f"{mode}: OK recipient={recip}")
print(f"identity file: {len(blob)} bytes sha256={hashlib.sha256(blob).hexdigest()}")
