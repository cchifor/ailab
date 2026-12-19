"""Fingerprint a legacy deployment or verify its survivors against frozen escrow."""
import argparse
import hashlib
import json
import re
import stat
import sys
import tarfile
from pathlib import Path


LIB = Path("usr/local/lib/reviewbot")
CONFIG = Path("etc/reviewbot")
UNITS = Path("etc/systemd/system")
SERVICE = UNITS / "reviewbot.service"
PROGRESS = Path("var/lib/reviewbot-removing.sha256")
REQUIRED = (LIB / "reviewbot.py", LIB / "review_chunks.py", LIB / "review_chunk_adapter.py",
            CONFIG / "config.json", SERVICE)


def entry(mode, uid, gid, stream=None):
    value = {"type": "directory", "mode": stat.S_IMODE(mode), "uid": uid, "gid": gid, "sha256": None}
    if stream is not None:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        value.update(type="file", sha256=digest.hexdigest())
    return value


def record(path, entries, *, directory=False):
    info = path.lstat()
    if directory and stat.S_ISDIR(info.st_mode):
        entries[str(path)] = entry(info.st_mode, info.st_uid, info.st_gid)
        for child in path.iterdir():
            if path == CONFIG:
                if child.name in ("pat", "webhook-secret", "router-key"):
                    continue  # never include separate credentials in workstation escrow
                if child.name not in ("config.json", "inhibit", "posting-disabled"):
                    raise SystemExit(f"Unexpected legacy config entry: {child}")
            record(child, entries, directory=stat.S_ISDIR(child.lstat().st_mode))
    elif not directory and stat.S_ISREG(info.st_mode):
        with path.open("rb") as stream:
            entries[str(path)] = entry(info.st_mode, info.st_uid, info.st_gid, stream)
    else:
        raise SystemExit(f"Unexpected legacy file type: {path}")


def local_units(entries):
    return sorted(path for path in map(Path, entries) if path.parent == UNITS and path != SERVICE)


def deployed(timers, original=None):
    # Removing a unit can hide it from systemctl before its drop-ins are
    # removed. Keep checking both paths for every previously verified timer.
    names = set(timers)
    for path in local_units(original or {}):
        if path.name.endswith((".timer", ".timer.d")):
            names.add(path.stem if path.name.endswith(".d") else path.name)

    entries = {}
    for path in (LIB, CONFIG, SERVICE):
        if path.exists() or path.is_symlink():
            record(path, entries, directory=path != SERVICE)
    for path in UNITS.iterdir():
        # Include orphaned reviewbot drop-ins even on the first inspection.
        name = path.stem if path.name.endswith(".d") else path.name
        if (path.name == "reviewbot.service.d" or name in names or
                re.fullmatch(r"reviewbot(?:-.*)?[.]timer", name, re.DOTALL)):
            record(path, entries, directory=path.name.endswith(".d"))
    return entries


def archived(path):
    # Compare numeric owners and modes in the tar headers. Extracting as the
    # workstation user would substitute local ownership and apply its umask.
    entries = {}
    with tarfile.open(path) as archive:
        for member in archive:
            if member.name in entries or not (member.isdir() or member.isfile()):
                raise SystemExit(f"Unexpected archive member: {member.name}")
            stream = archive.extractfile(member) if member.isfile() else None
            entries[member.name] = entry(member.mode, member.uid, member.gid, stream)
    return entries


def encode(entries):
    return json.dumps(entries, sort_keys=True) + "\n"


def require_complete(entries):
    for path in REQUIRED:
        if str(path) not in entries or entries[str(path)]["type"] != "file":
            raise SystemExit(f"Missing required legacy file: {path}")


def check(database, expected, timers):
    header = f"{database}:{expected}\n"
    if PROGRESS.exists() or PROGRESS.is_symlink():
        if not stat.S_ISREG(PROGRESS.lstat().st_mode):
            raise SystemExit("Invalid removal progress file")
        progress = PROGRESS.read_bytes()
        body = progress[len(header):] + b"\n"
        if not progress.startswith(header.encode("ascii")) or hashlib.sha256(body).hexdigest() != expected:
            raise SystemExit("Removal progress does not match the pinned digests")
        original = json.loads(body)
        current = deployed(timers, original)
        for path, value in current.items():
            if original.get(path) != value:
                raise SystemExit(f"New or changed legacy entry: {path}")
        status = "resuming"
    else:
        original = current = deployed(timers)
        if current:
            require_complete(current)
            if hashlib.sha256(encode(current).encode("ascii")).hexdigest() != expected:
                raise SystemExit("Legacy manifest does not match workstation escrow")
        status = "verified"

    print(json.dumps({"status": status if current else "absent",
                      "units": ["/" + str(path) for path in local_units(current)],
                      "progress": header + encode(original).rstrip("\n")}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", nargs=2, metavar=("DATABASE_SHA256", "MANIFEST_SHA256"))
    action.add_argument("--tar", type=Path)
    parser.add_argument("--timers", type=json.loads, help="JSON array from legacy-timers.sh")
    args = parser.parse_args()
    if args.tar:
        entries = archived(args.tar)
    else:
        if not isinstance(args.timers, list) or not all(
                isinstance(t, str) and re.fullmatch(r"[^/\s]+[.]timer", t) for t in args.timers):
            parser.error("--timers requires a JSON array of discovered timer unit names")
        if args.check:
            check(*args.check, timers=args.timers)
            return
        entries = deployed(args.timers)
    require_complete(entries)
    sys.stdout.write(encode(entries))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, tarfile.TarError) as error:
        raise SystemExit(str(error))
