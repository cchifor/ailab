"""Verify a tier-0 bundle OFFLINE: unlock the escrow identity with the passphrase on STDIN, decrypt the bundle in memory,
and check it completely. Run in the compose service `escrow` (no network). Writes nothing.
  usage: verify-bundle.py tier0-<ts>.tar.age        (a file name under ESCROW_DIR)
Checks: unique member names; membership == MANIFEST.json + itself; every size and sha256; the manifest's recipient; every
REQUIRED member present and non-empty; cluster/secrets.json carries every required key; exactly one raft snapshot, and it
is internally consistent; the names file (if present) matches the manifest.
Prints only counts, names and OK, or FAILED with a reason that carries no secret. Never anything about the passphrase.
"""
import hashlib, io, json, os, sys, tarfile

sys.path.insert(0, "/tools")
from pyrage import decrypt, passphrase as pp, x25519  # noqa: E402
from escrow_common import REQUIRED, check_secrets_json, check_snapshot, fail  # noqa: E402

OUT = os.environ.get("ESCROW_OUT", "/out")
if len(sys.argv) != 2 or "/" in sys.argv[1] or not sys.argv[1].endswith(".tar.age"):
    fail("usage: verify-bundle.py tier0-<ts>.tar.age")
bundle = sys.argv[1]
pw = sys.stdin.buffer.read().decode("utf-8", "replace").rstrip("\r\n")
if not pw or "\n" in pw:
    fail("stdin must hold the passphrase on one line")
recip = open(f"{OUT}/escrow-recipient.txt").read().strip()
try:
    ident = x25519.Identity.from_str(pp.decrypt(open(f"{OUT}/escrow-identity.age", "rb").read(), pw).decode())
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
        names = t.getnames()
        if len(names) != len(set(names)):
            fail("duplicate member names in the bundle")
        got = {m.name: t.extractfile(m).read() for m in t.getmembers() if m.isfile()}
except tarfile.TarError:
    fail(f"{bundle} is not a gzip tar after decryption")
del plain
if set(got) != set(names) or "MANIFEST.json" not in got:
    fail("the bundle has non-file members or no MANIFEST.json")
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
nf = f"{OUT}/{bundle[:-len('.tar.age')]}.names.txt"
if os.path.isfile(nf):
    listed = sorted(line.split(None, 1)[1].strip() for line in open(nf) if line.strip())
    if listed != sorted(members):
        fail("the names file does not match MANIFEST.json")
print(f"verify-bundle: OK {bundle}: {len(members)} members + MANIFEST.json, created {man.get('created')}, "
      f"{len(REQUIRED)} required present, raft snapshot consistent"
      + (", names file matches" if os.path.isfile(nf) else ""))
