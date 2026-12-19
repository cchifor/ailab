"""API self-test with a DUMMY passphrase (no owner secret involved)."""
import os, pyrage
from pyrage import passphrase as pp, x25519
i = x25519.Identity.generate(); r = i.to_public()
b = pp.encrypt(str(i).encode(), "dummy-passphrase-for-selftest")
assert x25519.Identity.from_str(pp.decrypt(b, "dummy-passphrase-for-selftest").decode()).to_public().__str__() == str(r)
p = os.urandom(32); assert pyrage.decrypt(pyrage.encrypt(p, [x25519.Recipient.from_str(str(r))]), [i]) == p
print("selftest OK; header:", b[:22])
