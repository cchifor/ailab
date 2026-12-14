"""The drill's two passes over a decrypted artifact, as pure stream functions (phase 2.5, D4 and D7).

Pass 1 (`hash_stream`) reads ALL the plaintext, so age authenticates its final chunk before anything is extracted or
imported, and compares digest and count with the manifest; for a tar it also validates the listing. Pass 2 (`feed_stream`)
forwards the plaintext to the restore command while hashing it too: the second decryption is bound to the same digest, so
bytes replaced between the passes fail, and an early-stopping consumer is drained and reported.
"""
import hashlib
import subprocess
import tarfile

from . import lib

CHUNK = 1 << 20


class Tee:
    """File-like that hashes and counts everything read through it."""

    def __init__(self, src):
        self.src, self.h, self.n = src, hashlib.sha256(), 0

    def read(self, size=-1):
        block = self.src.read(size)
        self.h.update(block)
        self.n += len(block)
        return block

    def drain(self):
        while self.read(CHUNK):
            pass

    def matches(self, rec):
        return (self.h.hexdigest(), self.n) == (rec["plain_sha256"], rec["plain_bytes"])


def tar_members(stream):
    members = []
    with tarfile.open(fileobj=stream, mode="r|") as tf:
        for m in tf:
            kind = "d" if m.isdir() else "f" if m.isreg() else "l" if m.issym() else "h" if m.islnk() else "x"
            members.append({"name": m.name, "type": kind, "linkname": m.linkname, "uid": m.uid, "gid": m.gid})
    return members


def hash_stream(src, rec, is_tar):
    tee, codes = Tee(src), []
    if is_tar:
        try:
            codes += lib.check_tar_members(tar_members(tee))
        except tarfile.TarError:
            codes.append("tar-unreadable")
    tee.drain()  # nothing may stop at an archive boundary
    if not tee.matches(rec):
        codes.append("plaintext-mismatch")
    return sorted(set(codes))


def feed_stream(src, argv, rec):
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    tee, broken, codes = Tee(src), False, []
    while True:
        block = tee.read(CHUNK)
        if not block:
            break
        if not broken:
            try:
                proc.stdin.write(block)
            except OSError:
                broken = True
    try:
        proc.stdin.close()
    except OSError:
        codes.append("consumer-stdin-close")
    if proc.wait() != 0:
        codes.append("consumer-failed")
    if broken:
        codes.append("consumer-stopped-early")
    if not tee.matches(rec):
        codes.append("plaintext-mismatch")
    return sorted(set(codes))
