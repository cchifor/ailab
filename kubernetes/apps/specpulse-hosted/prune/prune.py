"""Deletes the old restore points on the volume `customers`, all but the newest two. Run once, by job.yaml.

A restore point is a directory `/data/.pre-roll-<YYYYMMDD>-<first 8 of the new digest>[-<n>]` with one copy of each
workspace's database (docs/runbooks/specpulse-hosted.md, "Updating the image"). The site never opens one.

The newest is the one with the latest day in its name. Two of one day differ in no other way by name, so among them the
time decides at which their copies were last written; a reader does not change that. Where the names and those times do not
choose the same two, nothing is deleted.

The rule does not decide alone. job.yaml gives the names that were reviewed: those to delete and the two to keep. If the rule
does not choose exactly these, or if the names are missing, nothing is deleted. So a further run with the same names deletes
nothing.

Every database that a restore point to delete holds has to be in both of those that stay. In the newest alone it would have
one copy and no other to go back to. There is no exception for a workspace that was given up: that is a change of this rule,
in a new reviewed pull request.

Only the two that are kept are read by content: the digests show that the deletion changed neither, and both are opened
before anything is deleted. Before each deletion they are compared with that reading once more, by names, inodes, sizes and
times. Of the old ones the size and the time are enough, and the volume's storage is spared the reading.

A copy whose name begins with `pre-model-accounts-` was saved by itself and is never deleted, wherever it lives. This could
meet one only inside a restore point: outside of those it looks at names alone, and only at those that begin with
`.pre-roll-`. If a restore point holds one, or a name that is not exactly `sp-<32 hex>.db` with its -wal, -shm and -journal,
the run is refused by the name, before any file is opened. A roll writes no other name.

A file is deleted or opened only as the one that was listed: the same inode, size and time, and no second name.

The last line is PRUNE_OK, PRUNE_REFUSED <why> (nothing was deleted by this run, or a file is kept in `.staged` and the line
says what was deleted before) or PRUNE_FAILED <step>. The log has the directories' names, sizes and times, and the digests of
the two that are kept. A file in one is named for a workspace, so the log has its number instead.
"""
import hashlib
import os
import re
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

START = ".pre-roll-"
NAME = re.compile(r"\.pre-roll-([0-9]{8})-[0-9a-f]{8}(-[0-9]+)?")
SAVED = "pre-model-accounts-"  # never opened, never deleted
COPY = re.compile(r"(sp-[0-9a-f]{32}\.db)(-wal|-shm|-journal)?")  # what a roll makes, and what SQLite makes beside it
STAGE = ".staged"  # in the restore point that is deleted. entries() refuses the name, so a run that finds one stops
KEEP = 2
FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Refused(Exception):
    """Found before anything was deleted. The text is safe to print."""


class Kept(Exception):
    """A file that is not the one that was listed was found in the staging directory, and is left there."""


class Failed(Exception):
    """Found after the deletion began."""


class File(NamedTuple):
    size: int
    written: int  # nanoseconds
    inode: tuple  # with its device
    sha256: str = ""  # of the two that are kept


def say(line):
    print(line, flush=True)


def day(name):
    found = NAME.fullmatch(name)
    if not found:
        raise Refused("a name that begins like a restore point's has another form")
    try:
        return datetime.strptime(found[1], "%Y%m%d").date()
    except ValueError:
        raise Refused(f"{name} has no day in its name") from None


def names(root):
    """Every restore point by name. Anything else that begins like one is refused: it would be left over, unseen."""
    found = sorted(name for name in os.listdir(root) if name.startswith(START))
    for name in found:
        if not NAME.fullmatch(name):
            raise Refused(f"{ascii(name)} begins like a restore point, and its name has another form")
        day(name)
        if not stat.S_ISDIR(os.lstat(name, dir_fd=root).st_mode):
            raise Refused(f"{name} is a link or a file, not a directory")
    return found


def entries(place, name):
    """The names in one restore point, open as `place`. Nothing is asked about a file before all of them are known."""
    found = sorted(os.listdir(place))
    if any(entry.lower().startswith(SAVED) for entry in found):
        raise Refused(f"a restore point holds a copy that is never deleted: {name}")
    if not all(COPY.fullmatch(entry) for entry in found):
        raise Refused(f"{name} holds a name that no roll writes")
    return found


def look(root, name):
    place = os.open(name, FOLDER, dir_fd=root)
    try:
        entries(place, name)
    finally:
        os.close(place)


def plain(name, now):
    """The File that `now` describes, which a stat of a file in `name` returned. A link, a directory or a file with a second
    name is refused."""
    if not stat.S_ISREG(now.st_mode):
        raise Refused(f"{name} holds something that is no file")
    if now.st_nlink != 1:
        raise Refused(f"{name} holds a file that has a second name")
    return File(now.st_size, now.st_mtime_ns, (now.st_dev, now.st_ino))


def listed(file):
    return file._replace(sha256="")


def read(root, name, content):
    """{file name: File} of one restore point, with the digests if `content`."""
    found = {}
    place = os.open(name, FOLDER, dir_fd=root)
    try:
        for entry in entries(place, name):
            found[entry] = plain(name, os.lstat(entry, dir_fd=place))
            if not content:
                continue
            with open(os.open(entry, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=place), "rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
                found[entry] = plain(name, os.fstat(file.fileno()))._replace(sha256=digest)
    finally:
        os.close(place)
    return found


def unchanged(root, points, kept):
    """What is kept is still what was read and opened. It costs a stat of each file and reads none."""
    for name in kept:
        if read(root, name, content=False) != {entry: listed(file) for entry, file in points[name].items()}:
            raise Refused(f"{name} is not what it was when it was read")


def databases(files):
    return [name for name in files if name.endswith(".db")]


def numbers(files):
    """{database: its number}, which the log has in place of the name. A log can be left without its database."""
    return {entry: at for at, entry in enumerate(sorted({COPY.fullmatch(entry)[1] for entry in files}), 1)}


def show(when, name, files):
    size = sum(file.size for file in files.values())
    say(f"{when} {name} files={len(files)} bytes={size}")
    number = numbers(files)
    for entry, file in files.items():
        database, rest = COPY.fullmatch(entry).groups(default="")
        what = f"database-{number[database]}{rest}"
        written = datetime.fromtimestamp(file.written / 1e9, UTC)
        digest = f" sha256={file.sha256}" if file.sha256 else ""
        say(f"{when} {name} {what} bytes={file.size} written={written:%Y-%m-%dT%H:%M:%SZ}{digest}")


def in_order(points):
    """The names, oldest first."""
    def written(name):  # one whose copies are gone was cut off in its deletion: the oldest of its day
        return max((points[name][entry].written for entry in databases(points[name])), default=0)

    order = sorted(points, key=lambda name: (day(name), written(name)))
    whole = [name for name in points if written(name)]
    kept, timed = order[-KEEP:], sorted(whole, key=written)[-KEEP:]
    if not all(written(name) for name in kept):
        raise Refused("one of the newest two holds no database")
    if len({written(name) for name in whole}) != len(whole):
        raise Refused("the copies of two restore points have one time, so it is not known which is the newer")
    if kept != timed:
        raise Refused("the names and the times of the copies do not say the same of which are the newest two")
    if set(databases(points[kept[0]])) - set(databases(points[kept[1]])):  # more is right: a new workspace
        raise Refused(f"{kept[1]} lacks a database that {kept[0]} holds")
    return order


def opens(root, name, files):
    """One that is kept: every database in it is whole. `immutable`: nothing is locked and no -wal or -shm is made beside the
    file, so it needs no room and changes nothing. SQLite would not see what a -wal holds then, so there may be none."""
    for entry, at in numbers(files).items():
        if entry not in files:
            raise Refused(f"{name} database-{at} is missing: there is a log and not its database")
        if any(files[entry + rest].size for rest in ("-wal", "-journal") if entry + rest in files):
            raise Refused(f"{name} database-{at} has a log beside it: it was not closed")
        if not files[entry].size:  # to SQLite an empty file is an empty database, and whole
            raise Refused(f"{name} database-{at} is empty")
        path = Path(root, name, entry).absolute()
        if plain(name, os.lstat(path)) != listed(files[entry]):  # SQLite opens by the path, and would follow a link
            raise Refused(f"{name} database-{at} is not the file that was read")
        try:
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
                answer = conn.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.Error as error:
            raise Refused(f"{name} database-{at} does not open ({type(error).__name__})") from None
        if answer != [("ok",)]:
            raise Refused(f"{name} database-{at} fails its integrity check")
        say(f"opens {name} database-{at} integrity_check=ok")


def is_listed(place, name, entry, file):
    try:
        return plain(name, os.lstat(entry, dir_fd=place)) == listed(file)
    except Refused:
        return False


def delete(root, name, files):
    """The files that were listed, one by one, then the directory. Whatever a kill leaves of it is a restore point still, by
    its name, and an old one. After a kill between two files the next run deletes the rest.

    Linux has no deletion by inode, so another file could take the name between a comparison and a deletion. So a file is
    first moved, in one step and without a copy, into a directory of its own, compared there again, and only then deleted. One
    that is not the listed file stays there. After a kill while that directory exists, the next run refuses by its name,
    and a person has to look: a file in it was not deleted."""
    if not NAME.fullmatch(name):
        raise Failed("delete: this is not a restore point's name")
    place = os.open(name, FOLDER, dir_fd=root)
    try:
        found = entries(place, name)
        if set(found) - set(files):
            raise Failed(f"delete: {name} holds a file that was not there before")
        for entry in found:
            if plain(name, os.lstat(entry, dir_fd=place)) != listed(files[entry]):
                raise Failed(f"delete: {name} holds a file that is not the one that was listed")
            os.mkdir(STAGE, 0o700, dir_fd=place)
            stage = os.open(STAGE, FOLDER, dir_fd=place)
            try:
                os.rename(entry, entry, src_dir_fd=place, dst_dir_fd=stage)
                if not is_listed(stage, name, entry, files[entry]):
                    database, rest = COPY.fullmatch(entry).groups(default="")
                    raise Kept(f"{name} database-{numbers(files)[database]}{rest}")
                os.unlink(entry, dir_fd=stage)
            finally:
                os.close(stage)
            os.rmdir(STAGE, dir_fd=place)
        os.fsync(place)
    finally:
        os.close(place)
    os.rmdir(name, dir_fd=root)
    os.fsync(root)


def prune(data, delete_only, keep_only):
    """Both are the reviewed names, in any order."""
    try:
        root = os.open(data, FOLDER)
    except OSError as error:
        raise Refused(f"the volume cannot be opened: {type(error).__name__} {error.errno}") from None
    freed = deleted = 0
    step = "before"
    try:
        found = names(root)
        say(f"restore points: {len(found)}")
        for name in found:
            look(root, name)
        points = {}
        for name in found:
            points[name] = read(root, name, content=False)
            show("before", name, points[name])
        if len(points) < KEEP:
            raise Refused(f"{len(points)} restore points, wanted {KEEP} or more")
        order = in_order(points)
        kept = order[-KEEP:]
        for name in kept + order[:-KEEP]:
            what, files = "keep" if name in kept else "delete", points[name]
            say(f"will {what} {name} files={len(files)} bytes={sum(file.size for file in files.values())}")
        if sorted(delete_only) != sorted(order[:-KEEP]) or sorted(keep_only) != sorted(kept):
            raise Refused("the names to delete and to keep are not the reviewed names")
        for name in order[:-KEEP]:
            for entry, at in numbers(points[name]).items():
                if not all(entry in points[stays] for stays in kept):
                    raise Refused(f"{name} database-{at} is not in both of the restore points that stay")
        for name in kept:
            first, points[name] = points[name], read(root, name, content=True)
            show("keep", name, points[name])
            if {entry: listed(file) for entry, file in points[name].items()} != first:
                raise Refused(f"{name} was written to while it was read")
        for name in kept:
            opens(data, name, points[name])
        if len(order) == KEEP:
            say("nothing to delete")
        for name in order[:-KEEP]:
            unchanged(root, points, kept)
            step = "delete"
            delete(root, name, points[name])
            size = sum(file.size for file in points[name].values())
            freed, deleted = freed + size, deleted + 1
            say(f"deleted {name} bytes={size}")
        step = "after" if deleted else step
        left = names(root)
        after = {name: read(root, name, content=True) for name in left if name in kept}
        for name, files in after.items():
            show("after", name, files)
        if left != sorted(kept):
            raise Failed(f"after: {len(left)} restore points are there, and not the two that were kept")
        for name in kept:
            if after[name] != points[name]:
                raise Failed(f"after: {name} is not what it was before")
    except Kept as what:
        raise Refused(f"{what} was not the file that was listed. It is kept in {STAGE} there, and nothing more is deleted. "
                      f"Restore points deleted before: {deleted}") from None  # fmt: skip
    except Refused as why:
        if step == "before":
            raise
        raise Failed(f"{step}: {why}") from None
    except Failed:
        raise
    except Exception as error:  # its text can hold the name of a file, and so a workspace's
        why = f"{type(error).__name__} {getattr(error, 'errno', '')}".strip()
        if step == "before":
            raise Refused(f"a restore point cannot be read: {why}") from None
        raise Failed(f"{step}: {why}") from None
    finally:
        os.close(root)
    return f"PRUNE_OK kept={KEEP} deleted={deleted} freed_bytes={freed}"


def main(argv):
    try:
        if len(argv) != 3:
            raise Refused("the reviewed names are missing")
        data, delete_only, keep_only = argv
        say(prune(data, delete_only.split(), keep_only.split()))
    except Refused as why:
        say(f"PRUNE_REFUSED {why}")
        return 1
    except Failed as why:
        say(f"PRUNE_FAILED {why}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
