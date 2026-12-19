"""Fingerprint the legacy deployment relative to / or an extracted escrow tree."""
import hashlib
import json
import re
import stat
import sys
from pathlib import Path


LIB = Path("usr/local/lib/reviewbot")
CONFIG = Path("etc/reviewbot")
UNITS = Path("etc/systemd/system")
SERVICE = UNITS / "reviewbot.service"
REQUIRED = (LIB / "reviewbot.py", LIB / "review_chunks.py", LIB / "review_chunk_adapter.py",
            CONFIG / "config.json", SERVICE)


class PartialDeployment(Exception):
    """Some required files are gone, but the deployment is not absent."""


def record(path, entries, *, directory=False):
    mode = path.lstat().st_mode
    if directory and stat.S_ISDIR(mode):
        entries[str(path)] = None
        for child in path.iterdir():
            record(child, entries, directory=stat.S_ISDIR(child.lstat().st_mode))
    elif not directory and stat.S_ISREG(mode):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        entries[str(path)] = digest.hexdigest()
    else:
        raise SystemExit(f"Unexpected legacy file type: {path}")


def manifest():
    extras = [p for p in UNITS.iterdir() if p.name == "reviewbot.service.d" or
              re.fullmatch(r"reviewbot(?:-.*)?[.]timer(?:[.]d)?", p.name, re.DOTALL)]
    # A missing required file during retirement is distinct from an absent
    # deployment. Still reject symlinks and special files anywhere that remains.
    if not extras and not any(p.is_symlink() or p.exists() for p in (LIB, CONFIG, SERVICE)):
        return None
    missing = []
    for parent in (LIB, CONFIG):
        if not parent.exists() and not parent.is_symlink():
            missing.append(parent)
        elif not stat.S_ISDIR(parent.lstat().st_mode):
            raise SystemExit(f"Unexpected legacy directory type: {parent}")
    entries = {}
    for path in REQUIRED:
        try:
            record(path, entries)
        except FileNotFoundError:
            missing.append(path)
    for path in extras:
        record(path, entries, directory=path.name.endswith(".d"))
    if missing:
        raise PartialDeployment(f"Partial legacy deployment, missing {missing[0]}")
    return (json.dumps(entries, sort_keys=True) + "\n").encode("ascii")


if __name__ == "__main__":
    try:
        data = manifest()
    except PartialDeployment as error:
        if sys.argv[1:] == ["--digest"]:
            print("partial")
            sys.exit(0)
        raise SystemExit(str(error))
    except OSError as error:
        raise SystemExit(str(error))
    if sys.argv[1:] == ["--digest"]:
        print(hashlib.sha256(data).hexdigest() if data else "absent")
    elif data:
        sys.stdout.buffer.write(data)
    else:
        raise SystemExit("No legacy deployment to archive")
