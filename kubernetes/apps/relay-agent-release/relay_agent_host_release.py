#!/usr/bin/env python3
"""The release manifest of the Proxmox host tier: what is signed, and how a tag carries its signature.

Relay VM-per-agent provider (relay issue 1051), host tier. Three readers, and they must agree byte for byte:

  * the in-cluster signer (scripts/relay_agent_host_signer.py, which runs a copy of this file): builds the
    manifest of an owner-created release tag and has OpenBao transit sign it;
  * the release workflow (scripts/relay-agent-host-sign.py): rebuilds the manifest, verifies that signature under
    the committed public key and pushes the signature tag;
  * each Proxmox host's pull wrapper (ansible/roles/relay_agent_host_pull/files/relay-agent-host-pull.py):
    rebuilds the manifest from its own reading of the mirror and verifies the signature against the key
    pinned on the host. The host loads the copy of this file that an earlier VERIFIED release installed
    under /usr/local/lib/relay-agent-host, never the copy of the checkout it is about to verify.

The contract:

    release tag     any tag name that fully matches the host's pattern. The pattern is a regular expression
                    with exactly one group, the sequence: decimal digits, no leading zero, at least 1.
                    A higher sequence is a newer release. The tag may be lightweight or annotated.
    manifest        canonical JSON, one line, keys sorted, a trailing newline:
                    {"commit": <40 hex>, "sequence": <int>, "tag": <name>, "tree": <40 hex>, "version": 1}
    signature       ECDSA P-256 over SHA-256 of the manifest bytes, ASN.1 DER, as OpenBao transit returns it
                    for `transit/sign/<key>/sha2-256` (the base64 text after `vault:v<n>:`) and as
                    `openssl dgst -sha256 -verify` reads it.
    signature tag   an ANNOTATED tag named `<release tag>.sig` on the same commit. Its message is one JSON
                    document: {"manifest": <the manifest object>, "signature": <base64 of the DER bytes>}.
                    The name never matches a release pattern, so it is never a candidate itself.

Standard library only. It talks to nothing.

    python scripts/relay_agent_host_release.py manifest --tag T --commit C --tree R --pattern P
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import sys

VERSION = 1
SIGNATURE_SUFFIX = ".sig"
MAX_SEQUENCE = 10**9
HEX40 = re.compile(r"[0-9a-f]{40}")
# What a release tag name may be made of, whatever the pattern says: no path tricks, no option look-alike.
TAG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
MANIFEST_KEYS = {"commit", "sequence", "tag", "tree", "version"}
# A DER ECDSA P-256 signature is at most 72 bytes. Anything much longer is not one.
MAX_SIGNATURE_BYTES = 80


class ReleaseError(ValueError):
    """The tag, the pattern, the manifest or the signature message breaks the contract."""


def compile_pattern(pattern):
    """The release tag pattern, compiled. It must have exactly one group: the sequence."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise ReleaseError("the release tag pattern is not set")
    try:
        compiled = re.compile(pattern)
    except re.error as error:
        raise ReleaseError(f"the release tag pattern is not a regular expression: {error}") from error
    if compiled.groups != 1:
        raise ReleaseError(f"the release tag pattern must have exactly one group (the sequence), not {compiled.groups}")
    return compiled


def sequence_of(tag, pattern):
    """The sequence of a release tag, or None when the name is not a release tag of this pattern."""
    compiled = compile_pattern(pattern) if isinstance(pattern, str) else pattern
    if not isinstance(tag, str) or not TAG_NAME.fullmatch(tag) or tag.endswith(SIGNATURE_SUFFIX):
        return None
    if ".." in tag or tag.endswith("/") or tag.endswith(".lock"):
        return None
    match = compiled.fullmatch(tag)
    if match is None:
        return None
    digits = match.group(1)
    if digits is None or not re.fullmatch(r"[1-9][0-9]{0,9}", digits):
        return None
    sequence = int(digits)
    return sequence if sequence <= MAX_SEQUENCE else None


def signature_tag(tag):
    """The name of the tag that carries the signature of release tag `tag`."""
    return tag + SIGNATURE_SUFFIX


def manifest(tag, commit, tree, sequence):
    """The manifest object. Every value is checked: a manifest is never built from an unchecked string."""
    if not isinstance(tag, str) or not TAG_NAME.fullmatch(tag):
        raise ReleaseError(f"not a release tag name: {tag!r}")
    for name, value in (("commit", commit), ("tree", tree)):
        if not isinstance(value, str) or not HEX40.fullmatch(value):
            raise ReleaseError(f"{name} is not a full lower-case SHA-1 object id: {value!r}")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or not 1 <= sequence <= MAX_SEQUENCE:
        raise ReleaseError(f"sequence is not a whole number from 1 to {MAX_SEQUENCE}: {sequence!r}")
    return {"commit": commit, "sequence": sequence, "tag": tag, "tree": tree, "version": VERSION}


def canonical(document):
    """The bytes that are signed: sorted keys, no spaces, ASCII, one trailing newline."""
    return (json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def canonical_manifest(tag, commit, tree, sequence):
    return canonical(manifest(tag, commit, tree, sequence))


def encode_signature_message(document, signature_b64):
    """The message of the signature tag. `signature_b64` is OpenBao's value with or without `vault:v<n>:`."""
    if not isinstance(signature_b64, str):
        raise ReleaseError("the signature is not text")
    text = signature_b64.strip()
    prefixed = re.fullmatch(r"vault:v[0-9]+:(.+)", text)
    if prefixed:
        text = prefixed.group(1)
    _decode_signature(text)
    checked = manifest(document.get("tag"), document.get("commit"), document.get("tree"), document.get("sequence"))
    return json.dumps({"manifest": checked, "signature": text}, sort_keys=True, indent=2) + "\n"


def _decode_signature(text):
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ReleaseError(f"the signature is not base64: {error}") from error
    if not 8 <= len(raw) <= MAX_SIGNATURE_BYTES or raw[0] != 0x30:
        raise ReleaseError("the signature is not a DER ECDSA signature")
    return raw


def decode_signature_message(text):
    """(manifest object, signature bytes) from the message of a signature tag. Refuses anything else in it."""
    try:
        document = json.loads(text)
    except (TypeError, ValueError) as error:
        raise ReleaseError(f"the signature tag's message is not JSON: {error}") from error
    if not isinstance(document, dict) or set(document) != {"manifest", "signature"}:
        raise ReleaseError("the signature tag's message must hold exactly `manifest` and `signature`")
    claimed = document["manifest"]
    if not isinstance(claimed, dict) or set(claimed) != MANIFEST_KEYS:
        raise ReleaseError(f"the manifest must hold exactly {sorted(MANIFEST_KEYS)}")
    if claimed["version"] != VERSION:
        raise ReleaseError(f"manifest version {claimed['version']!r} is not {VERSION}")
    checked = manifest(claimed["tag"], claimed["commit"], claimed["tree"], claimed["sequence"])
    if not isinstance(document["signature"], str):
        raise ReleaseError("the signature is not text")
    return checked, _decode_signature(document["signature"])


def main(argv=None):
    parser = argparse.ArgumentParser(description="Print the canonical release manifest of a host-tier tag.")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("manifest")
    one.add_argument("--tag", required=True)
    one.add_argument("--commit", required=True)
    one.add_argument("--tree", required=True)
    one.add_argument("--pattern", required=True, help="the release tag pattern; the sequence is its one group")
    args = parser.parse_args(argv)
    try:
        sequence = sequence_of(args.tag, args.pattern)
        if sequence is None:
            raise ReleaseError(f"{args.tag!r} is not a release tag of the pattern")
        sys.stdout.buffer.write(canonical_manifest(args.tag, args.commit, args.tree, sequence))
    except ReleaseError as error:
        print(f"relay_agent_host_release: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
