"""Stream capture, publication and authenticated read-back for the hosted SpecPulse backup (phase 2.5, D4).

`capture_stream` runs a producer (a `kubectl exec` of passthru, or in rehearsal `docker exec`), recomputes the digest
and byte count over the received PLAINTEXT before age sees it, and refuses the artifact on any mismatch, missing frame or
nonzero status. It holds only the public recipient: it never decrypts. `relay_authenticated` is the drill's side: it
drains the decryptor to the end so a consumer that stops at an archive boundary cannot hide a bad final age chunk.
"""
import hashlib
import os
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


def sha256_file(path):
    h, n = hashlib.sha256(), 0
    with open(path, "rb") as f:
        while True:
            block = f.read(CHUNK)
            if not block:
                return h.hexdigest(), n
            h.update(block)
            n += len(block)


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
            enc.stdin.write(block)
        enc.stdin.close()
        remote = prod.wait()
        t.join(timeout=10)
        age_rc = enc.wait()
        if age_rc != 0:
            codes.append("age-status")
        codes += lib.verify_stream(passthru.parse_frame(bytes(err)), h.hexdigest(), count, remote)
        if codes:
            raise CaptureError(",".join(sorted(set(codes))))
        cipher_sha, cipher_bytes = sha256_file(out)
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


def verify_public(set_dir, artifacts):
    """Public-key-only check of a staged or published set: every ciphertext exists, has the expected size and sha256, and
    is read in full. It does NOT decrypt, so the set stays UNVERIFIED until a drill."""
    bad = []
    for name, want in artifacts.items():
        p = pathlib.Path(set_dir) / name
        if not p.is_file() or p.is_symlink():
            bad.append("missing-artifact")
            continue
        sha, n = sha256_file(p)
        if (sha, n) != (want["sha256"], want["bytes"]):
            bad.append("artifact-mismatch")
    return sorted(set(bad))


class SetLock:
    """No concurrent captures: an exclusive lock file next to the sets."""

    def __init__(self, root):
        self.path = pathlib.Path(root) / ".lock"

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise lib.Refusal("capture-in-progress") from None
        return self

    def __exit__(self, *exc):
        os.close(self.fd)
        _cleanup(self.path)


def publish(staging, final):
    """Atomic: the set appears under its final name only with its completion marker, written last."""
    staging, final = pathlib.Path(staging), pathlib.Path(final)
    if final.exists():
        raise lib.Refusal("generation-exists")
    marker = staging / "COMPLETE"
    marker.write_text("complete\n")
    os.rename(staging, final)
    return final


def relay_authenticated(decryptor_argv, consumer_argv, expect_sha, expect_bytes, stdin_file):
    """Pipe decryptor -> consumer through us. We always drain the decryptor to EOF (age authenticates its final chunk
    only there), compare the plaintext digest and count with the manifest, and check both exit codes. Returns codes."""
    codes = []
    with open(stdin_file, "rb") as src:
        dec = subprocess.Popen(decryptor_argv, stdin=src, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        cons = subprocess.Popen(consumer_argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        h, n, broken = hashlib.sha256(), 0, False
        while True:
            block = dec.stdout.read(CHUNK)
            if not block:
                break
            h.update(block)
            n += len(block)
            if not broken:
                try:
                    cons.stdin.write(block)
                except (BrokenPipeError, OSError):
                    broken = True
        try:
            cons.stdin.close()
        except OSError:
            pass
        if dec.wait() != 0:
            codes.append("decrypt-failed")
        if cons.wait() != 0:
            codes.append("consumer-failed")
        if broken:
            codes.append("consumer-stopped-early")
        if (h.hexdigest(), n) != (expect_sha, expect_bytes):
            codes.append("plaintext-mismatch")
        dec.stdout.close()
    return sorted(set(codes))
