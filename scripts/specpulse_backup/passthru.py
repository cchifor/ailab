"""Binary pass-through: forwards stdin to stdout unchanged, and reports what it forwarded.

Runs at the producer (the copy pod, the CNPG primary) so the workstation can tell a complete stream from a cut one.
`sha256sum` and a byte counter consume their input; this forwards the SAME bytes and writes ONE frame to stderr at EOF:

    SPDIGEST <sha256 hex> <byte count>

It exits nonzero on any write error, and writes no frame then. stdlib only; run as `python -I passthru.py`.
"""
import hashlib
import os
import sys

CHUNK = 1 << 20


def run(src, dst, err) -> int:
    digest, count = hashlib.sha256(), 0
    try:
        while True:
            block = src.read(CHUNK)
            if not block:
                break
            digest.update(block)
            count += len(block)
            dst.write(block)
        dst.flush()
    except (OSError, ValueError):
        return 2
    err.write(("SPDIGEST %s %d\n" % (digest.hexdigest(), count)).encode())
    err.flush()
    return 0


def parse_frame(stderr_bytes: bytes):
    """The LAST well-formed frame in a stderr capture, or None. Returns (hexdigest, count)."""
    frame = None
    for line in stderr_bytes.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == b"SPDIGEST" and len(parts[1]) == 64 and parts[2].isdigit():
            try:
                int(parts[1], 16)
            except ValueError:
                continue
            frame = (parts[1].decode(), int(parts[2]))
    return frame


if __name__ == "__main__":
    sys.exit(run(sys.stdin.buffer, sys.stdout.buffer, os.fdopen(2, "wb", closefd=False)))
