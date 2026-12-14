"""Stream capture, publication and authenticated read-back for the hosted SpecPulse backup (phase 2.5, D4).

`capture_stream` runs a producer (a `kubectl exec` of passthru, or in rehearsal `docker exec`), recomputes the digest
and byte count over the received PLAINTEXT before age sees it, and refuses the artifact on any mismatch, missing frame or
nonzero status. It holds only the public recipient: it never decrypts. Every wait and write is bounded by the caller's deadline.
"""
import hashlib
import os
import uuid
import pathlib
import select
import subprocess
import threading
import time

from . import lib, passthru

CHUNK = 1 << 20
STDERR_CAP = 1 << 20


class CaptureError(Exception):
    """The message is a list of codes; it never carries data, paths or tool output."""


def _drain_stderr(pipe, sink):
    while True:
        block = pipe.read(65536)
        if not block:
            return
        if len(sink) < STDERR_CAP:
            sink.extend(block[: STDERR_CAP - len(sink)])


def sha256_file(path, deadline=None):
    """Digest and size of a file. With a deadline, every chunk read checks it: slow storage cannot overrun the outage budget."""
    h, n = hashlib.sha256(), 0
    with open(path, "rb") as f:
        while True:
            if deadline is not None and time.time() > deadline:
                raise CaptureError("deadline")
            block = f.read(CHUNK)
            if not block:
                return h.hexdigest(), n
            h.update(block)
            n += len(block)


def _write_all(fd, data, deadline):
    """Write everything to a NON-BLOCKING pipe, never past the deadline: a writable select result does not guarantee a
    blocking write would finish, so a stalled age cannot hold the outage open."""
    os.set_blocking(fd, False)
    view = memoryview(data)
    while view:
        if time.time() > deadline:
            raise CaptureError("deadline")
        if not select.select([], [fd], [], 0.5)[1]:
            continue
        try:
            n = os.write(fd, view[:65536])
        except BlockingIOError:
            continue
        view = view[n:]


def _wait(proc, deadline):
    left = deadline - time.time()
    try:
        return proc.wait(timeout=max(left, 0.1))
    except subprocess.TimeoutExpired:
        proc.kill()
        raise CaptureError("deadline") from None


def capture_stream(producer_argv, recipient, staging, name, deadline_epoch, age="age"):
    """Returns the artifact record. Deletes the staged file on any failure."""
    staging = pathlib.Path(staging)
    staging.mkdir(parents=True, exist_ok=True, mode=0o700)
    out = staging / (name + ".age")
    prod = enc = None
    codes = []
    try:
        prod = subprocess.Popen(producer_argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        err = bytearray()
        t = threading.Thread(target=_drain_stderr, args=(prod.stderr, err), daemon=True)
        t.start()
        enc = subprocess.Popen([age, "-r", recipient, "-o", str(out)], stdin=subprocess.PIPE)
        h, count = hashlib.sha256(), 0
        fd = prod.stdout.fileno()
        while True:
            if time.time() > deadline_epoch:
                prod.kill()
                raise CaptureError("deadline")
            if not select.select([fd], [], [], 1.0)[0]:
                continue  # a stalled producer is bounded by the deadline, never by a blocking read
            block = os.read(fd, CHUNK)
            if not block:
                break
            h.update(block)
            count += len(block)
            _write_all(enc.stdin.fileno(), block, deadline_epoch)
        enc.stdin.close()
        remote = _wait(prod, deadline_epoch)
        t.join(timeout=10)
        age_rc = _wait(enc, deadline_epoch)
        if age_rc != 0:
            codes.append("age-status")
        codes += lib.verify_stream(passthru.parse_frame(bytes(err)), h.hexdigest(), count, remote)
        if codes:
            raise CaptureError(",".join(sorted(set(codes))))
        cipher_sha, cipher_bytes = sha256_file(out, deadline_epoch)
        os.chmod(out, 0o600)
        return {"name": name + ".age", "plain_sha256": h.hexdigest(), "plain_bytes": count,
                "sha256": cipher_sha, "bytes": cipher_bytes}
    except CaptureError:
        _cleanup(out)
        raise
    except Exception as exc:  # noqa: BLE001 - only a code leaves
        _cleanup(out)
        raise CaptureError("capture-" + type(exc).__name__) from None
    finally:
        for p in (prod, enc):
            if p is not None and p.poll() is None:
                p.kill()
            for f in (p.stdout, p.stdin, p.stderr) if p is not None else ():
                if f is not None and not f.closed:
                    try:
                        f.close()
                    except OSError:
                        pass


def _cleanup(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def verify_public(set_dir, artifacts, deadline=None):
    """Public-key-only check of a staged or published set: every ciphertext exists, has the expected size and sha256, and
    is read in full (each read bounded by the deadline). It does NOT decrypt, so the set stays UNVERIFIED until a drill."""
    bad = []
    for name, want in artifacts.items():
        p = pathlib.Path(set_dir) / name
        if not p.is_file() or p.is_symlink():
            bad.append("missing-artifact")
            continue
        sha, n = sha256_file(p, deadline)
        if (sha, n) != (want["sha256"], want["bytes"]):
            bad.append("artifact-mismatch")
    return sorted(set(bad))


class SetLock:
    """No concurrent captures: an exclusive lock file next to the sets. It records a TOKEN (also written to run/copy.json) so a
    recovery can prove that the lock and the copy record belong to the same, dead, capture."""

    def __init__(self, root):
        self.path = pathlib.Path(root) / ".lock"
        self.token = uuid.uuid4().hex

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise lib.Refusal("capture-in-progress") from None
        os.write(self.fd, self.token.encode())
        return self

    def __exit__(self, *exc):
        os.close(self.fd)
        _cleanup(self.path)


def publish(staging, final, deadline=None):
    """Atomic: the set appears under its final name only with its completion marker, written last. Never after the deadline."""
    staging, final = pathlib.Path(staging), pathlib.Path(final)
    if final.exists():
        raise lib.Refusal("generation-exists")
    if deadline is not None and time.time() > deadline:
        raise CaptureError("deadline")
    marker = staging / "COMPLETE"
    marker.write_text("complete\n")
    os.rename(staging, final)
    return final
