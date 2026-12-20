"""Ordered handoff evidence shared by both caps and their remote alarms."""
from cap_journal import Trip

MARKERS = ("legacy.drained", "hold.start", "hold.ready", "hold.drained",
           "cut.start", "cut.ready", "finish.authorized", "finish")


def markers(directory, finish=None):
    if not directory.is_dir():
        raise Trip("missing control directory")
    # Owner publishes the independent handoff in a read-only mount.
    paths = [directory / name for name in MARKERS[:-2]]
    paths.extend([directory / "owner" / "finish.authorized", finish or directory / "finish"])
    present = [path.is_file() for path in paths]
    if present != sorted(present, reverse=True):
        raise Trip("out of order activation files")
    return sum(present)


def advance(index, new):
    if new not in (index, index + 1):
        raise Trip("missing or skipped activation")
    return new
