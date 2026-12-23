#!/usr/bin/python3 -I
"""Refuse to start the reviewer on a malformed credential file, without ever printing its value.

reviewer.service runs this as ExecStartPre= over the copies systemd projects into
$CREDENTIALS_DIRECTORY for that start, so every start of either release checks the exact bytes
the main process reads. The rule is this deployment's, applied to every file it is given: a
regular file (not a symlink), not empty, at most one trailing newline, and otherwise only bytes
0x21..0x7e (printable ASCII with no whitespace or control character). That is reviewer 0.3.5's
rule for the forge token, and stricter than 0.3.5 for webhook_secret (0.3.5 accepts spaces) and
the router key (0.3.5 strips surrounding whitespace), on purpose.

LoadCredential= follows a symlink at the source path and projects the target as a regular file,
so as ExecStartPre= this never sees a symlink; it still checks the target's bytes. A source
symlink is refused before that instead: by reviewer-secrets-ready.service on every start when
pr_reviewer_packaged_secrets_from_openbao is set (both hosts), by the converge's regular-file
assert, and by the hand pre-flight over /run/reviewer-secrets/*, which lstats the source.

Prints one line per path, naming only the file's basename: `PASS <name> len=N` (N excludes the
trailing newline) or `FAIL <name> <reason>` with a fixed reason. Exits 1 if any file fails and
2 without arguments. Stdlib only; run it with `python3 -I`.
"""
import os
import stat
import sys


def check(path):
    name = os.path.basename(path)
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False, f"FAIL {name} not a regular file"
        # O_NOFOLLOW and the fstat close the window between the lstat and the open.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return False, f"FAIL {name} not a regular file"
            data = handle.read()
    except OSError:
        return False, f"FAIL {name} unreadable"
    if data.endswith(b"\n"):
        data = data[:-1]
    if not data:
        return False, f"FAIL {name} empty"
    if any(byte < 0x21 or byte > 0x7E for byte in data):
        return False, f"FAIL {name} disallowed byte"
    return True, f"PASS {name} len={len(data)}"


def main(paths):
    if not paths:
        print("usage: reviewer-credential-check.py PATH...", file=sys.stderr)
        return 2
    ok = True
    for path in paths:
        passed, line = check(path)
        print(line, flush=True)
        ok = ok and passed
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
