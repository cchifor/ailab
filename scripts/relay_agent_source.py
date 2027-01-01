"""The key that the source of the Relay agent VM applier is verified with, as a file of this repository (ADR 0052, condition 8).

kubernetes/apps/relay-agent-source/forge.asc is the public half of the key the forge signs its merges with. This module says
what may stand there: exactly one OpenPGP public key, without a subkey, or the committed "not there yet". One key only, because
source-controller accepts a signature of ANY key in that Secret. It reads bytes and needs no gpg.

    scripts/relay_agent_plan_review.py   proposes the file, as the forge serves the key
    scripts/relay_agent_guards.py        writes the same bytes into the admission guards
"""
import base64
import hashlib
import re

KEY = "kubernetes/apps/relay-agent-source/forge.asc"
UNSET = "UNSET: the pull request relay-agent/forge-key brings the public key of the forge.\n"
MAX = 8192
ARMOR = re.compile(r"-----BEGIN PGP PUBLIC KEY BLOCK-----\n(?:[A-Za-z]+: [^\n]*\n)*\n((?:[A-Za-z0-9+/=]{1,76}\n)+?)"
                   r"(?:=[A-Za-z0-9+/]{4}\n)?-----END PGP PUBLIC KEY BLOCK-----\n")
PUBLIC_KEY, USER_ID, SIGNATURE = 6, 13, 2  # RFC 9580, 5


class Problem(Exception):
    """That is not the public half of one key."""


def packets(data):
    """(tag, body) of each OpenPGP packet, for the lengths GnuPG writes. Anything else is refused."""
    at = 0
    while at < len(data):
        head = data[at]
        at += 1
        if head & 0xC0 == 0xC0:
            tag, first = head & 0x3F, data[at]
            if first < 192:
                size, at = first, at + 1
            elif first < 224:
                size, at = ((first - 192) << 8) + data[at + 1] + 192, at + 2
            else:
                raise Problem("a packet with a length this tool does not read")
        elif head & 0x80 and head & 3 < 3:
            tag, wide = (head >> 2) & 0xF, 1 << (head & 3)
            size, at = int.from_bytes(data[at:at + wide], "big"), at + wide
        else:
            raise Problem("not an OpenPGP packet")
        if at + size > len(data):
            raise Problem("a packet ends after the data")
        yield tag, data[at:at + size]
        at += size


def fingerprint(text):
    """The fingerprint of the one public key in TEXT, in the 40 hex digits that gpg prints. Raises for anything else."""
    found = ARMOR.fullmatch(text) if len(text) <= MAX else None
    if not found:
        raise Problem("not one armored OpenPGP public key")
    try:
        parts = list(packets(base64.b64decode(found[1].replace("\n", ""), validate=True)))
    except (ValueError, IndexError):
        raise Problem("the key cannot be read") from None
    keys = [body for tag, body in parts if tag == PUBLIC_KEY]
    if len(keys) != 1 or parts[0][0] != PUBLIC_KEY or {tag for tag, _ in parts} != {PUBLIC_KEY, USER_ID, SIGNATURE}:
        raise Problem("expected one public key with its name and its own signature, and nothing else")
    if keys[0][:1] != b"\x04":
        raise Problem("not a version 4 key")
    return hashlib.sha1(b"\x99" + len(keys[0]).to_bytes(2, "big") + keys[0]).hexdigest().upper()


def evidence(record, key):
    """What the record of ADR 0052's condition 8 lacks, or None. KEY is the text of forge.asc. The condition is met when the
    cluster has said that it verified a commit with the committed key, so the record names both."""
    owner = pinned(key)
    if owner is None:
        return "no key of the forge is committed"
    if not re.search(r"`[0-9a-f]{40}`", record):
        return "it names no commit that the cluster has verified"
    if f"`{owner[-16:]}`" not in record:
        return f"it does not name the committed key, {owner[-16:]}"
    return None


def pinned(text):
    """The fingerprint of the committed key, or None while there is none."""
    return None if text == UNSET else fingerprint(text)
