"""Verify a tier-0 bundle OFFLINE: unlock the escrow identity with the passphrase on STDIN, decrypt the bundle in memory,
and check it completely. Run in the compose service `escrow` (no network). Writes nothing.
  usage: verify-bundle.py tier0-<ts>.tar.age        (a file name under ESCROW_DIR; its .names.txt must be beside it)
Checks: unique member names; membership == MANIFEST.json + itself; every size and sha256; the manifest's recipient; every
REQUIRED member present and non-empty; cluster/secrets.json carries every required key; exactly one raft snapshot, and it
is internally consistent; the names file lists exactly the manifest's names and sizes.
Prints only counts, names and OK, or FAILED with a reason that carries no secret. Never anything about the passphrase.
"""
import hashlib, io, json, os, re, sys, tarfile

sys.path.insert(0, "/tools")
from pyrage import decrypt, passphrase as pp, x25519  # noqa: E402
from escrow_common import (  # noqa: E402
    REQUIRED, check_secrets_json, check_snapshot, fail, read_identity_blob, read_passphrase,
)

OUT = os.environ.get("ESCROW_OUT", "/out")
if len(sys.argv) != 2 or not re.fullmatch(r"[A-Za-z0-9._-]+\.tar\.age", sys.argv[1]):
    fail("usage: verify-bundle.py tier0-<ts>.tar.age")
bundle = sys.argv[1]
nf = f"{OUT}/{bundle[:-len('.tar.age')]}.names.txt"
if not os.path.isfile(nf):
    fail(f"{os.path.basename(nf)} is missing; it travels with the bundle")
blob = read_identity_blob(f"{OUT}/escrow-identity.age")
pw = read_passphrase()
recip = open(f"{OUT}/escrow-recipient.txt").read().strip()
try:
    ident = x25519.Identity.from_str(pp.decrypt(blob, pw).decode())
except Exception:
    fail("the passphrase does not unlock escrow-identity.age")
del pw
if str(ident.to_public()) != recip:
    fail("escrow-identity.age does not match escrow-recipient.txt")
try:
    plain = decrypt(open(f"{OUT}/{bundle}", "rb").read(), [ident])
except Exception:
    fail(f"{bundle} does not decrypt with the escrow identity")
del ident
try:
    with tarfile.open(fileobj=io.BytesIO(plain), mode="r:gz") as t:
        mems = t.getmembers()
        names = [m.name for m in mems]
        if len(names) != len(set(names)):
            fail("duplicate member names in the bundle")
        if not all(m.isfile() for m in mems):
            fail("the bundle has non-file members")
        got = {m.name: t.extractfile(m).read() for m in mems}
except (tarfile.TarError, EOFError, OSError):
    fail(f"{bundle} is not a complete gzip tar after decryption")
del plain
if "MANIFEST.json" not in got:
    fail("the bundle has no MANIFEST.json")
man = json.loads(got.pop("MANIFEST.json"))
members = man.get("members", {})
if man.get("recipient") != recip:
    fail("MANIFEST.json names a different recipient")
if set(got) != set(members):
    fail(f"membership differs from MANIFEST.json: extra {sorted(set(got) - set(members))}, "
         f"missing {sorted(set(members) - set(got))}")
for n, meta in members.items():
    if len(got[n]) != meta["size"] or hashlib.sha256(got[n]).hexdigest() != meta["sha256"]:
        fail(f"member {n} does not match MANIFEST.json")
for n in REQUIRED:
    if not got.get(n):
        fail(f"required member {n} is missing or empty")
check_secrets_json(got["cluster/secrets.json"])
snaps = [n for n in got if n.startswith("cluster/openbao-raft-") and n.endswith(".snap")]
if len(snaps) != 1:
    fail(f"want exactly one raft snapshot, found {len(snaps)}")
check_snapshot(got[snaps[0]])
listed = {}
for line in open(nf):
    if line.strip():
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit() or parts[1].strip() in listed:
            fail("the names file has a malformed or repeated line")
        listed[parts[1].strip()] = int(parts[0])
if listed != {n: m["size"] for n, m in members.items()}:
    fail("the names file does not list exactly the manifest's names and sizes")
print(f"verify-bundle: OK {bundle}: {len(members)} members + MANIFEST.json, created {man.get('created')}, "
      f"{len(REQUIRED)} required present, raft snapshot consistent, names file matches")
