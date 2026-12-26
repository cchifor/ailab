"""The Job that deletes the old restore points of the hosted site (kubernetes/apps/specpulse-hosted/prune): its script on
directory trees with real small SQLite files, every refusal and a kill after every single deletion; then its manifest.
Pure Python and PyYAML, no cluster and no docker."""
import contextlib
import copy
import datetime
import errno
import hashlib
import importlib.util
import io
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
PRUNE = REPO / "kubernetes/apps/specpulse-hosted/prune"
FLUX = REPO / "kubernetes/apps/clusters/ai/specpulse-hosted-prune.yaml"
IMAGE = "registry.chifor.me/specpulse/specpulse@sha256:b437c5eceaacda2c870e4fb78b5edea057e810d38c38ec002a5aa27a6620a04a"
# The names that were reviewed, from the listing on the pull request, oldest first. job.yaml has the same.
DELETE = """.pre-roll-20261218-ca70b60e .pre-roll-20261219-cfe62ea9 .pre-roll-20261220-73d75774 .pre-roll-20261220-16e7e3c0
            .pre-roll-20261223-80bb608e .pre-roll-20261224-534a11a7 .pre-roll-20261224-84756564""".split()
KEEP = ".pre-roll-20261224-2aecf021 .pre-roll-20261225-b437c5ec".split()
APP = REPO / "kubernetes/apps/specpulse-hosted/app/deployment.yaml"
spec = importlib.util.spec_from_file_location("hosted_prune", PRUNE / "prune.py")
prune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune)

ONE, TWO, NEW = ("sp-" + letter * 32 + ".db" for letter in "abc")  # made up: the names of a copy's files
# Oldest first. Two pairs of one day, and there the order of the names is not the order in time.
POINTS = [".pre-roll-20260101-ffffffff", ".pre-roll-20260101-11111111", ".pre-roll-20260102-22222222",
          ".pre-roll-20260103-eeeeeeee", ".pre-roll-20260103-33333333-2"]  # fmt: skip


SAVED = "pre-model-accounts-0027-20261218.db"  # the operator's rule: never selected and never touched, wherever it lives


class Killed(BaseException):
    """What nothing in the script catches."""


class Script(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory()
        self.addCleanup(made.cleanup)
        self.data = pathlib.Path(made.name, "data")
        (self.data / "workspaces").mkdir(parents=True)
        (self.data / "workspaces/live").write_text("live")
        (self.data / ".clone-1").mkdir()
        (self.data / ".clone-1/kept").write_text("another tool's")

    def database(self, path, rows):
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE things(id INTEGER PRIMARY KEY, body TEXT, twice TEXT GENERATED ALWAYS AS (body || body))")
            conn.executemany("INSERT INTO things(body) VALUES(?)", [(f"row {n} " * 20,) for n in range(rows)])
            conn.execute("CREATE INDEX by_body ON things(body)")
            conn.execute("PRAGMA user_version = 3")

    def point(self, name, hours, files=(ONE,)):
        place = self.data / name
        place.mkdir(mode=0o700)
        for file in files:
            self.database(place / file, 100 + hours)
        self.when(name, hours)

    def when(self, name, hours):
        at = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC).timestamp() + hours * 3600
        for file in (self.data / name).iterdir():
            os.utime(file, (at, at))

    def points(self, count=5):
        for hours, name in zip((1, 2, 25, 49, 50)[-count:], POINTS[-count:], strict=True) if count else ():
            self.point(name, hours, (ONE, TWO))

    def tree(self):
        return {str(path.relative_to(self.data)): os.readlink(path) if path.is_symlink() else
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "directory"
                for path in sorted(self.data.rglob("*"))}  # fmt: skip

    def there(self):
        return sorted(path.name for path in self.data.glob(".pre-roll-*"))

    def reviewed(self):
        """What the Job is given: the names, as they are on the volume when the pull request is reviewed."""
        there = self.there()
        return [" ".join(name for name in names if name in there) for names in (POINTS[:3], POINTS[3:])]

    def run_it(self, reviewed=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = prune.main([str(self.data), *(self.reviewed() if reviewed is None else reviewed)])
        text = out.getvalue()
        self.assertNotRegex(text, r"sp-[0-9a-f]|row [0-9]")  # no name of a workspace, no row
        self.assertEqual(len(re.findall(r"^PRUNE_", text, re.M)), 1)
        return code, text.splitlines()

    def refused(self, why, reviewed=None):
        before = self.tree()
        code, lines = self.run_it(reviewed)
        self.assertEqual(code, 1, lines[-1])
        self.assertTrue(lines[-1].startswith("PRUNE_REFUSED ") and why in lines[-1], lines[-1])
        self.assertEqual(self.tree(), before, "a refusal changed something")
        return lines

    def test_all_but_the_newest_two_go_oldest_first(self):
        self.points()
        before = self.tree()
        self.sizes = {name: (self.data / name / ONE).stat().st_size for name in POINTS}
        sizes = {name: sum(f.stat().st_size for f in (self.data / name).iterdir()) for name in POINTS}
        code, lines = self.run_it()
        gone = sum(sizes[name] for name in POINTS[:3])
        self.assertEqual((code, lines[-1]), (0, f"PRUNE_OK kept=2 deleted=3 freed_bytes={gone}"))
        self.assertEqual(self.tree(), {path: what for path, what in before.items() if path.split("/")[0] not in POINTS[:3]})
        self.assertEqual([line.split()[1] for line in lines if line.startswith("deleted ")], POINTS[:3])
        self.assertEqual([line for line in lines if line.startswith("opens ")],
                         [f"opens {name} database-{n} integrity_check=ok" for name in POINTS[3:] for n in (1, 2)])  # fmt: skip
        told = {when: [line.split(" ", 1)[1] for line in lines if line.startswith(when + " ")] for when in ("before", "keep", "after")}
        self.assertEqual(len(told["before"]), 5 * 3)
        self.assertNotIn("sha256", "".join(told["before"]))
        self.assertEqual(sorted(told["after"]), sorted(told["keep"]))
        self.assertEqual(sorted(line.split(" sha256=")[0] for line in told["keep"]),
                         sorted(line for line in told["before"] if line.split()[0] in POINTS[3:]))  # fmt: skip
        for name in POINTS:
            size, digest = self.sizes[name], before[f"{name}/{ONE}"]
            self.assertTrue([line for line in told["before"] if line.startswith(f"{name} database-1 bytes={size} written=")])
            shown = [line for line in lines if " database-1 " in line and digest in line]
            self.assertEqual(len(shown), 2 if name in POINTS[3:] else 0)
        first_deletion = next(at for at, line in enumerate(lines) if line.startswith("deleted "))
        self.assertLess(max(at for at, line in enumerate(lines) if line.startswith(("before ", "keep ", "opens "))), first_deletion)

    def test_the_log_names_what_goes_and_what_stays_before_the_first_unlink(self):
        self.points()
        sizes = {name: sum(f.stat().st_size for f in (self.data / name).iterdir()) for name in POINTS}
        out, seen, real = io.StringIO(), [], os.unlink

        def then(*args, **kwargs):
            seen.append(out.getvalue())
            real(*args, **kwargs)

        with mock.patch.object(prune.os, "unlink", then), contextlib.redirect_stdout(out):
            self.assertEqual(prune.main([str(self.data), *self.reviewed()]), 0)
        self.assertEqual([line for line in seen[0].splitlines() if line.startswith("will ")],
                         [f"will keep {name} files=2 bytes={sizes[name]}" for name in POINTS[3:]]
                         + [f"will delete {name} files=2 bytes={sizes[name]}" for name in POINTS[:3]])  # fmt: skip
        self.assertEqual(out.getvalue().count("will "), 5)

    def test_other_names_than_the_reviewed_ones_delete_nothing(self):
        old, kept = POINTS[:3], POINTS[3:]
        for what, delete, keep in (
            ("one more on the volume", old[1:], kept), ("one more, kept in the review", old[1:], [old[0], *kept]),
            ("one fewer on the volume", [*old, ".pre-roll-20260102-99999999"], kept),
            ("another one to delete", [*old[:2], ".pre-roll-20260102-99999999"], kept),
            ("another one to keep", old, [kept[0], ".pre-roll-20260103-99999999"]), ("one fewer to keep", old, kept[1:]),
            ("one of each changed over", [*old[:2], kept[0]], [old[2], kept[1]]), ("the two lists changed over", kept, old),
            ("a name twice", [*old, old[0]], kept), ("no names", [], []), ("nothing to delete", [], kept),
            ("a name with a path", [f"./{old[0]}", *old[1:]], kept),
        ):  # fmt: skip
            with self.subTest(what):
                self.setUp()
                self.points()
                lines = self.refused("are not the reviewed names", (" ".join(delete), " ".join(keep)))
                self.assertEqual([line.split()[1:3] for line in lines if line.startswith("will ")],
                                 [["keep", name] for name in kept] + [["delete", name] for name in old])  # fmt: skip

    def test_a_roll_since_the_review_deletes_nothing(self):
        self.points()
        reviewed = self.reviewed()
        self.point(".pre-roll-20260104-44444444", 90, (ONE, TWO))
        self.refused("are not the reviewed names", reviewed)

    def test_a_second_run_with_the_same_names_deletes_nothing(self):
        self.points()
        reviewed = self.reviewed()
        self.assertEqual(self.run_it(reviewed)[0], 0)
        self.refused("are not the reviewed names", reviewed)

    def test_the_order_of_the_reviewed_names_does_not_matter(self):
        self.points()
        self.assertEqual(self.run_it((" ".join(POINTS[2::-1]), "  ".join(POINTS[:2:-1]) + "\n"))[0], 0)
        self.assertEqual(self.there(), sorted(POINTS[3:]))

    def test_without_the_reviewed_names_nothing_is_done(self):
        self.points()
        for reviewed in ((), (" ".join(POINTS[:3]),), (*self.reviewed(), "x")):
            self.assertEqual(self.refused("are missing", reviewed)[:-1], [])

    def test_the_jobs_own_names_on_a_volume_as_it_was_listed(self):
        [box] = job()["spec"]["template"]["spec"]["containers"]
        for hours, name in enumerate(DELETE + KEEP):
            self.point(name, hours)
            (self.data / name / (ONE + "-wal")).write_bytes(b"")
            (self.data / name / (ONE + "-shm")).write_bytes(bytes(32768))
        self.saved(self.data / "backups")
        code, lines = self.run_it(box["command"][4:])
        self.assertEqual((code, lines[-1].split()[:3]), (0, ["PRUNE_OK", "kept=2", "deleted=7"]))
        self.assertEqual([line.split()[1] for line in lines if line.startswith("deleted ")], DELETE)
        self.assertEqual(self.there(), sorted(KEEP))

    def test_a_second_run_and_two_points_change_nothing(self):
        self.points()
        self.assertEqual(self.run_it()[0], 0)
        before = self.tree()
        code, lines = self.run_it()
        self.assertEqual((code, lines[-1]), (0, "PRUNE_OK kept=2 deleted=0 freed_bytes=0"))
        self.assertIn("nothing to delete", lines)
        self.assertEqual(self.tree(), before)

    def test_three_points(self):
        self.points(3)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.there(), sorted(POINTS[3:]))

    def test_one_and_none_are_refused(self):
        self.refused("0 restore points")
        self.point(POINTS[0], 1)
        self.refused("1 restore points")

    def test_the_newest_has_to_open(self):
        self.points(3)
        newest = self.data / POINTS[-1]
        whole = (newest / TWO).read_bytes()
        middle = whole.replace(b"row 9 ", b"row X ", 1)  # the table and its index differ: the file opens, and is not whole
        for what, why in ((middle, "fails its integrity check"), (b"no database" * 999, "does not open"), (b"", None),
                          (whole[:len(whole) // 2], "database-2")):  # fmt: skip
            with self.subTest(why):
                (newest / TWO).write_bytes(what)
                self.when(POINTS[-1], 50)
                if why is None:  # SQLite takes an empty file for an empty database, and says that it is whole
                    self.refused("is empty")
                else:
                    self.refused(why)
        (newest / TWO).write_bytes(whole)
        for rest in ("-wal", "-journal"):
            (newest / (ONE + rest)).write_bytes(b"x")
            self.refused("database-1 has a log beside it")
            (newest / (ONE + rest)).unlink()
        (newest / (ONE + "-wal")).write_bytes(b"")  # what a reader leaves
        (newest / (ONE + "-shm")).write_bytes(bytes(32768))
        self.when(POINTS[-1], 50)
        self.assertEqual(self.run_it()[0], 0)

    def test_a_damaged_old_point_stops_nothing(self):
        self.points(3)
        (self.data / POINTS[2] / ONE).write_bytes(b"damaged")
        self.when(POINTS[2], 25)
        self.assertEqual(self.run_it()[0], 0)

    def test_the_newest_two_have_to_hold_a_database(self):
        for at in (-1, -2):
            with self.subTest(at):
                self.setUp()
                self.points(3)
                for file in (ONE, TWO):
                    (self.data / POINTS[at] / file).unlink()
                self.refused("holds no database")

    def test_names_and_times_that_do_not_agree_are_refused(self):
        self.points()
        self.when(POINTS[2], 60)  # an older name with the latest copies
        self.refused("do not say the same")
        self.when(POINTS[2], 25)
        self.when(POINTS[4], 49)  # two of one day at one moment: which is the newest?
        self.refused("have one time")

    def test_the_newest_has_to_hold_each_database_of_the_one_before(self):
        self.points()
        (self.data / POINTS[4] / TWO).unlink()
        self.refused(f"{POINTS[4]} lacks a database that {POINTS[3]} holds")
        self.setUp()
        self.points()
        for name in POINTS[:4]:
            (self.data / name / TWO).unlink()  # a workspace that is new since then
        self.assertEqual(self.run_it()[0], 0)

    def test_a_database_of_an_older_one_has_to_be_in_both_that_are_kept(self):
        for what, without in (("both lack it", POINTS[3:]), ("the newest lacks it", POINTS[4:]), ("the other one lacks it", POINTS[3:4])):
            with self.subTest(what):
                self.setUp()
                for hours, name in enumerate(POINTS):
                    self.point(name, hours, (ONE,) if name in without else (ONE, TWO))
                with mock.patch.object(prune.hashlib, "file_digest", side_effect=AssertionError("it read a file")):
                    lines = self.refused(f"{POINTS[4]} lacks a database that {POINTS[3]} holds" if without == POINTS[4:]
                                         else f"{POINTS[0]} database-2 is not in both of the restore points that stay")  # fmt: skip
                self.assertFalse([line for line in lines if line.startswith(("keep ", "opens ", "deleted "))])

    def test_one_old_restore_point_alone_can_hold_the_last_copy(self):
        for last in (NEW, NEW + "-wal"):  # a log says too that there was a database
            for name in POINTS[:3]:
                with self.subTest(last, name=name):
                    self.setUp()
                    self.points()
                    if last == NEW:
                        self.database(self.data / name / NEW, 5)
                    else:
                        (self.data / name / last).write_bytes(b"x")
                    self.when(name, (1, 2, 25)[POINTS.index(name)])
                    self.refused(f"{name} database-3 is not in both")
                    for kept in POINTS[3:]:  # and with it in both of the others, that one can go
                        self.database(self.data / kept / NEW, 5)
                        self.when(kept, (49, 50)[POINTS.index(kept) - 3])
                    self.assertEqual(self.run_it()[0], 0)

    def test_the_other_one_that_is_kept_has_to_open_too(self):
        self.points()
        file = self.data / POINTS[3] / TWO
        whole = file.read_bytes()
        for what, why in ((b"", "database-2 is empty"), (whole[:len(whole) // 2], "database-2"), (b"no database" * 999, "does not open"),
                          (whole.replace(b"row 9 ", b"row X ", 1), "fails its integrity check")):  # fmt: skip
            with self.subTest(why):
                file.write_bytes(what)
                self.when(POINTS[3], 49)
                self.refused(why)
                self.refused(POINTS[3])
        file.write_bytes(whole)
        self.when(POINTS[3], 49)
        self.assertEqual(self.run_it()[0], 0)

    def test_a_log_in_one_that_is_kept_is_judged_without_its_database_too(self):
        for at in (3, 4):
            for name, what, why in ((NEW + "-wal", b"x", "a log and not its database"), (NEW + "-journal", b"", "a log and not its database"),
                                    (NEW + "-shm", b"", "a log and not its database"), (ONE + "-wal", b"x", "has a log beside it"),
                                    (TWO + "-journal", b"x", "has a log beside it")):  # fmt: skip
                with self.subTest(name, at=at, size=len(what)):
                    self.setUp()
                    self.points()
                    (self.data / POINTS[at] / name).write_bytes(what)
                    self.refused(why)

    def changes(self, at):
        """What can happen to a restore point that is kept while the run goes on."""
        place = self.data / POINTS[at]
        return {"a database is gone": (place / TWO).unlink, "it is written to": lambda: (place / TWO).write_bytes(b"other"),
                "a file is new": lambda: (place / NEW).write_bytes(b"new"),
                "it is gone": lambda: place.rename(self.data / "workspaces/aside")}  # fmt: skip

    def test_nothing_is_deleted_if_one_that_is_kept_changes_while_they_are_opened(self):
        for at in (3, 4):
            for what in self.changes(at):
                with self.subTest(what, at=at):
                    self.setUp()
                    self.points()
                    real = prune.opens

                    def then(root, name, files):
                        real(root, name, files)
                        if name == POINTS[4]:
                            self.changes(at)[what]()

                    with mock.patch.object(prune, "opens", then):
                        code, lines = self.run_it()
                    self.assertEqual((code, lines[-1].split()[0]), (1, "PRUNE_REFUSED"), lines[-1])
                    self.assertTrue(set(POINTS[:3]) <= set(self.there()))

    def test_no_further_one_is_deleted_if_one_that_is_kept_changes_between_two_deletions(self):
        for at in (3, 4):
            for what in self.changes(at):
                with self.subTest(what, at=at):
                    self.setUp()
                    self.points()
                    real = prune.delete

                    def then(root, name, files):
                        real(root, name, files)
                        if name == POINTS[0]:
                            self.changes(at)[what]()

                    with mock.patch.object(prune, "delete", then):
                        code, lines = self.run_it()
                    self.assertEqual((code, lines[-1].split(":")[0]), (2, "PRUNE_FAILED delete"), lines[-1])
                    self.assertTrue(set(POINTS[1:3]) <= set(self.there()))

    def test_a_swap_directly_before_a_database_is_opened_deletes_nothing(self):
        """After the comparison, where only the reading before the first deletion can see it."""
        for what in self.swaps(self.data):
            with self.subTest(what):
                self.setUp()
                self.points()
                real, done = sqlite3.connect, []

                def then(*args, **kwargs):
                    done or self.swaps(self.data / POINTS[3] / ONE)[what]()
                    done.append(args)
                    return real(*args, **kwargs)

                with mock.patch.object(prune.sqlite3, "connect", then):
                    code, lines = self.run_it()
                self.assertEqual((code, lines[-1].split()[0]), (1, "PRUNE_REFUSED"), lines[-1])
                self.assertEqual(self.there(), sorted(POINTS))

    def test_only_the_two_that_are_kept_are_read_by_content(self):
        self.points()
        opened, real = [], os.open

        def then(path, flags, *args, **kwargs):
            if not flags & os.O_DIRECTORY:
                opened.append(os.readlink(f"/proc/self/fd/{kwargs['dir_fd']}").rsplit("/", 1)[1])
            return real(path, flags, *args, **kwargs)

        with mock.patch.object(prune.os, "open", then):
            self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(sorted(opened), sorted(POINTS[3:] * 4))  # two files each, before and after

    def test_a_kept_one_that_is_written_to_while_it_is_read_is_refused(self):
        self.points()
        real, done = prune.hashlib.file_digest, []

        def then(file, how):
            done or os.utime(file.fileno(), (1, 1))
            done.append(file)
            return real(file, how)

        with mock.patch.object(prune.hashlib, "file_digest", then):
            self.refused("was written to while it was read")

    def test_a_reader_does_not_change_which_is_the_newest(self):
        self.points()
        for name in POINTS[:2]:
            (self.data / name / (ONE + "-shm")).write_bytes(b"made by a reader today")
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.there(), sorted(POINTS[3:]))

    def test_a_name_of_another_form_is_refused(self):
        self.points()
        for name in (".pre-roll-", ".pre-roll-20260101", ".pre-roll-20260101-FFFFFFFF", ".pre-roll-20260101-11111111-x",
                     ".pre-roll-20260101-11111111 ", ".pre-roll-20260101-11111111\n", ".pre-roll-..", ".pre-roll-20261301-11111111",
                     ".pre-roll-20260101-11111111-2-old"):  # fmt: skip
            with self.subTest(name):
                (self.data / name).mkdir()
                self.refused("has no day" if "202613" in name else "another form")
                (self.data / name).rmdir()
        root = os.open(self.data, os.O_RDONLY)
        self.addCleanup(os.close, root)
        for name in ("../data/" + POINTS[0], POINTS[0] + "/..", "workspaces", ".", "..", "/", ""):
            with self.assertRaises(prune.Failed):
                prune.delete(root, name, {})
        self.assertEqual(self.there(), sorted(POINTS))

    def test_a_link_is_refused_and_never_followed(self):
        self.points()
        outside = self.data.parent / "outside"
        outside.mkdir()
        (outside / ONE).write_text("outside")
        link = self.data / ".pre-roll-20260101-aaaaaaaa"
        link.symlink_to(outside)
        self.refused("is a link or a file")
        link.unlink()
        link.write_text("a file")
        self.refused("is a link or a file")
        link.unlink()
        for made in (lambda path: path.symlink_to(outside / ONE), lambda path: path.symlink_to(outside), pathlib.Path.mkdir):
            inside = self.data / POINTS[0] / NEW
            made(inside)
            self.refused("holds something that is no file")
            inside.rmdir() if inside.is_dir() and not inside.is_symlink() else inside.unlink()
        root = os.open(self.data, os.O_RDONLY)
        self.addCleanup(os.close, root)
        files = prune.read(root, POINTS[0], content=False)
        inside.symlink_to(outside / ONE)  # one that takes a listed file's place
        with self.assertRaises(prune.Refused):
            prune.delete(root, POINTS[0], {**files, NEW: files[ONE]})
        self.assertTrue(inside.is_symlink())
        self.assertEqual((outside / ONE).read_text(), "outside")
        (self.data / POINTS[1]).rename(outside / "moved")
        (self.data / POINTS[1]).symlink_to(outside / "moved")
        with self.assertRaises(OSError):
            prune.delete(root, POINTS[1], {})
        self.assertEqual(len(list((outside / "moved").iterdir())), 2)

    def saved(self, place, name=SAVED):
        place.mkdir(exist_ok=True)
        self.database(place / name, 40)
        os.utime(place / name, ns=(10**18 + 1, 10**18 + 1))
        return place / name

    def untouched(self, act):
        """`act` without a single call on a file that has the saved copy's name: not opened, not asked about, not removed."""
        asked = []

        def watched(real):
            def call(path, *args, **kwargs):
                asked.append(str(path))
                return real(path, *args, **kwargs)
            return call

        with contextlib.ExitStack() as held:
            for name in ("open", "lstat", "stat", "unlink", "rmdir", "rename", "mkdir"):
                held.enter_context(mock.patch.object(prune.os, name, watched(getattr(os, name))))
            held.enter_context(mock.patch.object(prune.sqlite3, "connect", watched(sqlite3.connect)))
            result = act()
        self.assertTrue(asked)
        self.assertFalse([path for path in asked if "pre-model-accounts" in path.lower()])
        return result

    def saved_is_refused(self, at, name=SAVED):
        self.points()
        file = self.saved(self.data / POINTS[at], name)
        before, state = self.tree(), file.stat().st_mtime_ns
        code, lines = self.untouched(self.run_it)
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1], f"PRUNE_REFUSED a restore point holds a copy that is never deleted: {POINTS[at]}")
        self.assertFalse([line for line in lines if line.startswith(("before ", "opens ", "deleted "))])
        self.assertEqual((self.tree(), file.stat().st_mtime_ns), (before, state))

    def test_pre_model_accounts_copy_is_never_selected_or_touched_in_an_old_restore_point(self):
        self.saved_is_refused(0)

    def test_pre_model_accounts_copy_is_never_selected_or_touched_in_the_newest(self):
        self.saved_is_refused(-1)

    def test_pre_model_accounts_copy_is_never_selected_or_touched_in_the_other_one_that_is_kept(self):
        self.saved_is_refused(-2)

    def test_pre_model_accounts_copy_is_never_selected_or_touched_whatever_follows_its_first_words(self):
        for name in ("pre-model-accounts-", "pre-model-accounts-0031-20270101.db-wal", "Pre-Model-Accounts-1.db", "pre-model-accounts-x.txt"):
            with self.subTest(name):
                self.setUp()
                self.saved_is_refused(1, name)
        for make in (pathlib.Path.mkdir, lambda path: path.symlink_to("/")):  # nor what has the name and is no file
            self.setUp()
            self.points()
            make(self.data / POINTS[1] / SAVED)
            before = self.tree()
            self.assertEqual(self.untouched(self.run_it)[0], 1)
            self.assertEqual(self.tree(), before)

    def saved_is_left(self, place):
        self.points()
        file = self.saved(place)
        before = (hashlib.sha256(file.read_bytes()).hexdigest(), file.stat())
        code, lines = self.untouched(self.run_it)
        self.assertEqual((code, lines[-1].split()[:3]), (0, ["PRUNE_OK", "kept=2", "deleted=3"]))
        now = file.stat()
        self.assertEqual((hashlib.sha256(file.read_bytes()).hexdigest(), now.st_mtime_ns, now.st_ino, now.st_size),
                         (before[0], before[1].st_mtime_ns, before[1].st_ino, before[1].st_size))  # fmt: skip
        self.assertFalse([line for line in lines if "pre-model" in line])

    def test_pre_model_accounts_copy_is_never_selected_or_touched_beside_the_restore_points(self):
        self.saved_is_left(self.data)

    def test_pre_model_accounts_copy_is_never_selected_or_touched_in_backups(self):
        self.saved_is_left(self.data / "backups")

    def test_pre_model_accounts_copy_that_appears_mid_run_is_never_touched(self):
        self.points()
        file = self.saved(self.data / "elsewhere")
        before = (file.read_bytes(), file.stat().st_mtime_ns)
        real = prune.opens

        def then(*args):
            real(*args)
            if args[1] == POINTS[-1]:  # the last one that is opened
                os.replace(file, self.data / POINTS[1] / SAVED)

        with mock.patch.object(prune, "opens", then):
            code, lines = self.untouched(self.run_it)
        self.assertEqual((code, lines[-1]), (2, f"PRUNE_FAILED delete: a restore point holds a copy that is never deleted: {POINTS[1]}"))
        self.assertEqual(sorted(path.name for path in (self.data / POINTS[1]).iterdir()), sorted([SAVED, ONE, TWO]))
        file = self.data / POINTS[1] / SAVED
        self.assertEqual((file.read_bytes(), file.stat().st_mtime_ns), before)

    def test_logs_that_a_killed_run_left_without_their_database_are_deleted(self):
        self.points()
        os.unlink(self.data / POINTS[0] / ONE)
        for rest in ("-journal", "-shm", "-wal"):
            (self.data / POINTS[0] / (ONE + rest)).write_text("x")
        code, lines = self.run_it()
        self.assertEqual((code, lines[-1].split()[:3]), (0, ["PRUNE_OK", "kept=2", "deleted=3"]))
        self.assertEqual(self.there(), sorted(POINTS[3:]))

    def test_anything_but_a_database_and_its_logs_is_refused_before_a_file_is_opened(self):
        stem = ONE.removesuffix(".db")
        for name in ("manifest.json", ".db", "sp-a.db", "sp-login.db", "identity.db", "app.db", "notes", stem, stem + "a.db", stem[:-1] + ".db",
                     stem.upper() + ".db", stem[:-1] + "g.db", stem[:-1] + "\N{FULLWIDTH DIGIT ONE}.db", NEW + ".bak", NEW + "-wal2",
                     NEW + "\n", " " + NEW, NEW + "-WAL"):  # fmt: skip
            for at in (0, -1):
                with self.subTest(name, at=at):
                    self.setUp()
                    self.points()
                    (self.data / POINTS[at] / name).write_text("x")
                    with mock.patch.object(prune.hashlib, "file_digest", side_effect=AssertionError("it read a file")):
                        self.refused("holds a name that no roll writes")

    def test_a_name_that_looks_like_pre_model_accounts_is_refused_and_nothing_is_deleted(self):
        for name in ("." + SAVED, " " + SAVED, "x-" + SAVED, SAVED.replace("-", "_"), SAVED.replace("-", "\N{EN DASH}"),
                     SAVED.replace("o", "\N{CYRILLIC SMALL LETTER O}", 1), SAVED.replace("s", "\N{LATIN SMALL LETTER LONG S}", 1)):  # fmt: skip
            for at in (0, -1):
                with self.subTest(ascii(name), at=at):
                    self.setUp()
                    self.points()
                    self.saved(self.data / POINTS[at], name)
                    with mock.patch.object(prune.hashlib, "file_digest", side_effect=AssertionError("it read a file")):
                        self.refused("holds a name that no roll writes")

    def swaps(self, file):
        """Each way to put something else in the place of `file`, with its size and time where it can have them."""
        def moved(make):
            def act():
                now = file.stat()
                aside = self.data / "workspaces/aside"
                os.replace(file, aside)
                make(aside, now)
            return act

        def copy(aside, now):
            file.write_bytes(aside.read_bytes())
            os.utime(file, ns=(now.st_mtime_ns, now.st_mtime_ns))

        def another(aside, now):
            file.write_bytes(b"another")

        return {"a copy with its size and time": moved(copy), "another file": moved(another),
                "a link": moved(lambda aside, now: file.symlink_to(aside)),
                "a second name": lambda: os.link(file, self.data / "workspaces/aside"),
                "a write": lambda: os.utime(file, (1, 1))}  # fmt: skip

    def test_a_file_swapped_for_another_of_the_same_name_before_its_deletion_is_not_deleted(self):
        for what in self.swaps(self.data):
            with self.subTest(what):
                self.setUp()
                self.points()
                file, real, seen = self.data / POINTS[1] / ONE, prune.opens, []

                def then(*args):
                    real(*args)
                    if args[1] == POINTS[-1]:
                        self.swaps(file)[what]()
                        seen.append(os.lstat(file))

                with mock.patch.object(prune, "opens", then):
                    code, lines = self.run_it()
                self.assertEqual((code, lines[-1].split(" holds ")[0]), (2, f"PRUNE_FAILED delete: {POINTS[1]}"))
                self.assertEqual((os.lstat(file).st_ino, os.lstat(file).st_mtime_ns), (seen[0].st_ino, seen[0].st_mtime_ns))
                self.assertEqual(self.there(), sorted(POINTS[1:]))  # the older one had gone before

    def test_the_newest_is_not_opened_if_its_file_was_swapped_after_the_reading(self):
        for what in self.swaps(self.data):
            with self.subTest(what):
                self.setUp()
                self.points()
                real = prune.opens

                def then(*args):
                    if args[1] != POINTS[-1]:
                        return real(*args)
                    self.swaps(self.data / POINTS[-1] / ONE)[what]()
                    with mock.patch.object(prune.sqlite3, "connect", side_effect=AssertionError("it opened the file")):
                        real(*args)

                with mock.patch.object(prune, "opens", then):
                    code, lines = self.run_it()
                self.assertEqual((code, lines[-1].split(".pre")[0]), (1, "PRUNE_REFUSED "))
                self.assertEqual(self.there(), sorted(POINTS))

    def test_a_file_with_a_second_name_is_refused(self):
        for at in (0, -1):
            self.setUp()
            self.points()
            os.link(self.data / POINTS[at] / ONE, self.data / "workspaces/second")
            self.refused("has a second name")

    def test_a_file_that_appears_in_an_old_restore_point_mid_run_is_not_deleted(self):
        self.points()
        real = prune.opens

        def then(*args):
            real(*args)
            (self.data / POINTS[0] / NEW).write_text("new")

        with mock.patch.object(prune, "opens", then):
            code, lines = self.run_it()
        self.assertEqual((code, lines[-1]), (2, f"PRUNE_FAILED delete: {POINTS[0]} holds a file that was not there before"))
        self.assertEqual(self.there(), sorted(POINTS))
        self.assertEqual(len(list((self.data / POINTS[0]).iterdir())), 3)

    def test_a_directory_that_is_not_empty_after_its_deletion_stays(self):
        """What appears between the last file's deletion and the directory's: the directory may only go empty."""
        for late in (NEW, SAVED):
            with self.subTest(late):
                self.setUp()
                self.points()
                file = self.saved(self.data / "elsewhere", late)
                before, real = file.read_bytes(), os.unlink

                def then(name, **kwargs):
                    real(name, **kwargs)
                    if name == TWO:
                        os.rename(file, self.data / POINTS[0] / late)

                with mock.patch.object(prune.os, "unlink", then):
                    code, lines = self.run_it()
                self.assertEqual((code, lines[-1]), (2, f"PRUNE_FAILED delete: OSError {errno.ENOTEMPTY}"))
                self.assertEqual((self.data / POINTS[0] / late).read_bytes(), before)
                self.assertEqual(self.there(), sorted(POINTS))

    def test_a_restore_point_that_appears_mid_run_is_not_deleted_and_fails_the_check_after(self):
        """Directly after the first listing: a newer one, one older than all, and one while there is nothing to delete."""
        for count, name, hours in ((5, ".pre-roll-20260104-44444444", 90), (5, ".pre-roll-20251231-55555555", 0),
                                   (2, ".pre-roll-20260104-44444444", 90)):  # fmt: skip
            with self.subTest(name, count=count):
                self.setUp()
                self.points(count)
                real, calls = prune.names, []

                def then(root):
                    found = real(root)
                    if not calls:
                        self.point(name, hours)
                    calls.append(found)
                    return found

                with mock.patch.object(prune, "names", then):
                    code, lines = self.run_it()
                self.assertEqual((code, lines[-1]), (2, "PRUNE_FAILED after: 3 restore points are there, and not the two that were kept"))
                self.assertEqual(self.there(), sorted([*POINTS[3:], name]))
                self.assertTrue((self.data / name / ONE).stat().st_size)

    def test_a_kill_after_each_deletion_is_finished_by_the_next_run(self):
        steps = 3 * 3  # of each of three points two files and the directory. A file is done when its staging directory is gone
        for at in range(1, steps + 1):
            with self.subTest(at):
                self.setUp()
                self.points()
                kept = {path: what for path, what in self.tree().items() if path.split("/")[0] not in POINTS[:3]}
                done = 0

                def then(real):
                    def call(*args, **kwargs):
                        nonlocal done
                        real(*args, **kwargs)
                        done += 1
                        if done == at:
                            raise Killed
                    return call

                with mock.patch.object(prune.os, "rmdir", then(os.rmdir)):
                    with self.assertRaises(Killed), contextlib.redirect_stdout(io.StringIO()):
                        prune.main([str(self.data), *self.reviewed()])
                code, lines = self.run_it()
                self.assertEqual((code, lines[-1].split()[0]), (0, "PRUNE_OK"), lines[-1])
                self.assertEqual(self.tree(), kept)

    def test_an_entry_substituted_directly_before_the_move_survives_in_the_staging_directory(self):
        for at, file, before in ((0, ONE, 0), (1, TWO, 1)):  # the first of all, and one after a whole restore point is gone
            for what in self.swaps(self.data):
                with self.subTest(what, at=at):
                    self.setUp()
                    self.points()
                    place, real, seen = self.data / POINTS[at], os.rename, []

                    def then(entry, *args, **kwargs):
                        if len(self.there()) == 5 - at and entry == file:
                            self.swaps(place / file)[what]()
                            seen.append(os.lstat(place / file))
                        return real(entry, *args, **kwargs)

                    with mock.patch.object(prune.os, "rename", then):
                        code, lines = self.run_it()
                    self.assertEqual((code, lines[-1]), (1, f"PRUNE_REFUSED {POINTS[at]} database-{at + 1} was not the file that was listed. "
                                      f"It is kept in .staged there, and nothing more is deleted. Restore points deleted before: {before}"))  # fmt: skip
                    now = os.lstat(place / ".staged" / file)
                    self.assertEqual((now.st_ino, now.st_mtime_ns), (seen[0].st_ino, seen[0].st_mtime_ns))
                    self.assertEqual(self.there(), sorted(POINTS[at:]))
                    self.refused(f"{POINTS[at]} holds a name that no roll writes")

    def test_an_entry_substituted_directly_before_the_real_unlink_survives_in_its_place(self):
        self.points()
        file, real = self.data / POINTS[0] / ONE, os.unlink

        def then(*args, **kwargs):
            if not file.exists():
                file.write_bytes(b"another")
            return real(*args, **kwargs)

        with mock.patch.object(prune.os, "unlink", then):
            code, lines = self.run_it()
        self.assertEqual((code, lines[-1]), (2, f"PRUNE_FAILED delete: OSError {errno.ENOTEMPTY}"))
        self.assertEqual(file.read_bytes(), b"another")
        self.assertEqual(self.there(), sorted(POINTS))

    def test_a_kill_while_a_file_is_staged_stops_the_next_run_and_the_moved_file_is_still_there(self):
        for call in ("mkdir", "rename", "unlink"):
            for at in range(1, 7):  # two files of each of three points
                with self.subTest(at, after=call):
                    self.setUp()
                    self.points()
                    before, done, real = self.tree(), [], getattr(os, call)

                    def then(*args, **kwargs):
                        real(*args, **kwargs)
                        done.append(args)
                        if len(done) == at:
                            raise Killed

                    with mock.patch.object(prune.os, call, then):
                        with self.assertRaises(Killed), contextlib.redirect_stdout(io.StringIO()):
                            prune.main([str(self.data), *self.reviewed()])
                    name, file = POINTS[(at - 1) // 2], (ONE, TWO)[(at - 1) % 2]
                    left = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in (self.data / name / ".staged").iterdir()}
                    self.assertEqual(left, {file: before[f"{name}/{file}"]} if call == "rename" else {})
                    with mock.patch.object(prune.hashlib, "file_digest", side_effect=AssertionError("it read a file")):
                        self.refused(f"{name} holds a name that no roll writes")

    def failing(self, change):
        """The run with something that happens on the volume directly after the last deletion."""
        real = os.rmdir

        def then(name, **kwargs):
            real(name, **kwargs)
            if name == POINTS[2]:
                change()

        with mock.patch.object(prune.os, "rmdir", then):
            code, lines = self.run_it()
        self.assertEqual(code, 2)
        return lines[-1]

    def test_what_is_left_has_to_be_the_two_as_they_were(self):
        def another():
            self.point(".pre-roll-20260104-44444444", 90)

        for change, wanted in ((another, "PRUNE_FAILED after: 3 restore points are there"),
                               (lambda: (self.data / POINTS[3] / ONE).write_bytes(b"other"), f"PRUNE_FAILED after: {POINTS[3]} is not"),
                               (lambda: (self.data / POINTS[4] / TWO).unlink(), f"PRUNE_FAILED after: {POINTS[4]} is not"),
                               (lambda: (self.data / ".pre-roll-x").mkdir(), "PRUNE_FAILED after: '.pre-roll-x'")):  # fmt: skip
            with self.subTest(wanted):
                self.setUp()
                self.points()
                self.assertTrue((line := self.failing(change)).startswith(wanted), line)

    def test_an_error_of_the_volume(self):
        self.points()
        with mock.patch.object(prune.os, "unlink", side_effect=OSError(5, "x", "sp-" + "a" * 32)):
            code, lines = self.run_it()
        self.assertEqual((code, lines[-1]), (2, "PRUNE_FAILED delete: OSError 5"))
        self.assertEqual(self.there(), sorted(POINTS))
        os.replace(self.data / POINTS[0] / ".staged" / ONE, self.data / POINTS[0] / ONE)  # it was moved, and is not gone
        (self.data / POINTS[0] / ".staged").rmdir()
        with mock.patch.object(prune.hashlib, "file_digest", side_effect=OSError(5, "x", "sp-" + "a" * 32)):
            self.refused("cannot be read: OSError 5")

    def test_an_error_that_nobody_expected_has_a_last_line_too(self):
        self.points()
        with mock.patch.object(prune, "opens", side_effect=KeyError("sp-" + "a" * 32)):
            self.refused("cannot be read: KeyError")
        with mock.patch.object(prune, "delete", side_effect=KeyError("sp-" + "a" * 32)):
            code, lines = self.run_it()
        self.assertEqual((code, lines[-1]), (2, "PRUNE_FAILED delete: KeyError"))
        self.data = self.data / "missing"
        self.assertEqual(self.run_it(), (1, [f"PRUNE_REFUSED the volume cannot be opened: FileNotFoundError {errno.ENOENT}"]))

    def test_as_the_job_calls_it_and_on_a_volume_that_cannot_be_written(self):
        """The newest is opened where nothing could be made beside it, so no file is made."""
        self.points(2)
        for path in (*(self.data / name for name in POINTS[3:]), self.data):
            path.chmod(0o500)
            self.addCleanup(path.chmod, 0o700)
        [box] = job()["spec"]["template"]["spec"]["containers"]
        command = [{"python": sys.executable, "/opt/prune/prune.py": str(PRUNE / "prune.py"), "/data": str(self.data),
                    " ".join(DELETE): "", " ".join(KEEP): " ".join(POINTS[3:])}.get(word, word) for word in box["command"]]  # fmt: skip
        done = subprocess.run(command, capture_output=True, text=True, env={})
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(done.stdout.splitlines()[-1], "PRUNE_OK kept=2 deleted=0 freed_bytes=0")


def load(path):
    return list(yaml.safe_load_all(path.read_text(encoding="utf-8")))


def job():
    [doc] = load(PRUNE / "job.yaml")
    return doc


def site():
    return next(doc for doc in load(APP) if doc["kind"] == "Deployment")["spec"]["template"]


RESTRICTED = {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}, "readOnlyRootFilesystem": True,
              "runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "seccompProfile": {"type": "RuntimeDefault"}}  # fmt: skip


def problems(doc):
    found = []

    def want(value, wanted, what):
        if value != wanted:
            found.append(f"{what}: {value!r}")

    template, live = doc["spec"]["template"], site()
    pod = template["spec"]
    want(doc["metadata"]["namespace"], "specpulse-hosted", "namespace")
    want(bool(re.fullmatch(r"prune-r[0-9]+", doc["metadata"]["name"])), True, "name")
    want(doc["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/force": "enabled"}, "annotations")
    want(set(doc["spec"]), {"backoffLimit", "activeDeadlineSeconds", "template"}, "the Job's fields")  # so no ttl
    want((doc["spec"]["backoffLimit"], doc["spec"]["activeDeadlineSeconds"]), (0, 10800), "tries and deadline")
    want(set(pod), {"restartPolicy", "automountServiceAccountToken", "enableServiceLinks", "affinity", "securityContext",
                    "containers", "volumes"}, "the pod's fields")  # fmt: skip
    want((pod["restartPolicy"], pod["automountServiceAccountToken"]), ("Never", False), "restarts and token")
    want(template["metadata"]["labels"]["app.kubernetes.io/name"], "specpulse-hosted-prune", "label")
    want(pod["securityContext"], live["spec"]["securityContext"], "the pod's security is the site's")
    want(pod.get("affinity"), {"podAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [
        {"labelSelector": {"matchLabels": {"app.kubernetes.io/name": "specpulse-hosted"}},
         "topologyKey": "kubernetes.io/hostname"}]}}, "beside the site")  # fmt: skip
    want(live["metadata"]["labels"]["app.kubernetes.io/name"], "specpulse-hosted", "the site's label")
    want(len(pod["containers"]), 1, "containers")
    box = pod["containers"][0]
    want(box["image"], IMAGE, "another image makes the Job run again. Do not change it with the site's: #2737 takes the Job out "
                              "before the next image")  # fmt: skip
    want(box["command"], ["python", "-I", "/opt/prune/prune.py", "/data", " ".join(DELETE), " ".join(KEEP)], "the reviewed names")
    want({"env", "envFrom", "args"} & set(box), set(), "an environment or arguments")
    want(box["securityContext"], RESTRICTED, "the container's security")
    want(set(box["resources"]), {"requests", "limits"}, "resources")
    want(set(box["resources"]["limits"]), {"memory"}, "limits")
    want(pod["volumes"], [
        {"name": "script", "configMap": {"name": "specpulse-hosted-prune", "defaultMode": 0o444}},
        {"name": "customers", "persistentVolumeClaim": {"claimName": "customers"}}], "volumes")  # fmt: skip
    want(box["volumeMounts"], [{"name": "script", "mountPath": "/opt/prune", "readOnly": True},
                               {"name": "customers", "mountPath": "/data"}], "mounts")  # fmt: skip
    return found


class Manifest(unittest.TestCase):
    def test_the_job(self):
        self.assertEqual(problems(job()), [])

    def test_the_contract_sees_what_is_wrong(self):
        pod = lambda doc: doc["spec"]["template"]["spec"]  # noqa: E731
        for what, change in {
            "retries": lambda doc: doc["spec"].update(backoffLimit=1),
            "a ttl": lambda doc: doc["spec"].update(ttlSecondsAfterFinished=60),
            "no force annotation": lambda doc: doc["metadata"].update(annotations={}),
            "a token": lambda doc: pod(doc).update(automountServiceAccountToken=True),
            "another image": lambda doc: pod(doc)["containers"][0].update(image="python:3.13"),
            "the site's next image": lambda doc: pod(doc)["containers"][0].update(image=IMAGE[:-1] + "b"),
            "another name": lambda doc: pod(doc)["containers"][0]["command"].__setitem__(4, " ".join(DELETE[1:])),
            "no names": lambda doc: pod(doc)["containers"][0].update(command=pod(doc)["containers"][0]["command"][:4]),
            "a Secret": lambda doc: pod(doc)["volumes"].append({"name": "x", "secret": {"secretName": "y"}}),
            "the registry's volume": lambda doc: pod(doc)["volumes"][1]["persistentVolumeClaim"].update(claimName="control"),
            "root": lambda doc: pod(doc)["containers"][0]["securityContext"].update(runAsUser=0),
            "anywhere": lambda doc: pod(doc).pop("affinity"),
            "the site's label": lambda doc: doc["spec"]["template"]["metadata"]["labels"].update(
                {"app.kubernetes.io/name": "specpulse-hosted"}),
        }.items():  # fmt: skip
            with self.subTest(what):
                doc = copy.deepcopy(job())
                change(doc)
                self.assertTrue(problems(doc))

    def test_flux_applies_it_and_nothing_waits_for_it(self):
        [made] = load(PRUNE / "kustomization.yaml")
        self.assertEqual(made["resources"], ["job.yaml"])
        self.assertEqual(made["configMapGenerator"], [
            {"name": "specpulse-hosted-prune", "namespace": "specpulse-hosted", "files": ["prune.py"]}])  # fmt: skip
        self.assertNotIn("generatorOptions", made)  # the name holds the content's hash
        [flux] = load(FLUX)
        self.assertEqual((flux["spec"]["path"], flux["spec"]["prune"], flux["spec"]["wait"]),
                         ("./kubernetes/apps/specpulse-hosted/prune", True, False))  # fmt: skip
        self.assertEqual(flux["spec"]["dependsOn"], [{"name": "specpulse-hosted-app"}])
        for path in FLUX.parent.glob("*.yaml"):
            for doc in load(path):
                names = [one["name"] for one in ((doc or {}).get("spec") or {}).get("dependsOn") or []]
                self.assertNotIn("specpulse-hosted-prune", names, path.name)

    def test_the_runbook_has_each_last_line(self):
        text = (REPO / "docs/runbooks/specpulse-hosted.md").read_text(encoding="utf-8")
        section = text.split("## Delete the old restore points\n")[1].split("\n## ")[0]
        for word in ("PRUNE_OK", "PRUNE_REFUSED", "PRUNE_FAILED", "prune-r1", "specpulse-hosted-prune-restore-points-out"):
            self.assertIn(word, section)


if __name__ == "__main__":
    unittest.main()
