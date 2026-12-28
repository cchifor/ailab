"""The nightly copy of the hosted site's registry off its volume: the program of the CronJob sp-registry-copy
(cronjob.yaml, which has the reasons). Standard library only, run by the site's own image.

  1. A consistent copy of /control/identity.db into the pod's memory, with SQLite's online backup. /control is mounted
     read-only and the site keeps running: nothing is written there, and no lock is held that a writer waits for.
  2. SQLite checks the copy, and its tables are counted.
  3. sops encrypts it for OpenBao's transit key and the owner's escrow key, straight onto the copies' volume.
  4. A manifest, checksums and the marker COMPLETE; one rename publishes the directory; then the oldest copies go.

Every failure that the program sees ends the run with a line that starts with FATAL and a status that is not 0. A
failure before the rename publishes and removes nothing, so a broken run never replaces or removes a good copy. A pod
that the kernel ends for memory, or that is killed, prints no such line.

NOTHING OF THE REGISTRY IS PRINTED OR WRITTEN IN THE CLEAR: a log line and the manifest hold times, sizes, checksums and
numbers of rows by table name. No message of SQLite's is printed, only the name of its error. What sops and bao write
to their error stream is discarded unread: a failure of theirs is named by this program, with the exit status.
"""
import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

SOURCE = os.environ.get("REGISTRY", "/control/identity.db")
COPIES = os.environ.get("COPIES", "/copies")  # the claim sp-registry-copies: ciphertext and manifests only
WORK = os.environ.get("WORK", "/work")  # memory, and gone with the pod: the only place that holds the registry in the clear
TOOLS = os.environ.get("TOOLS", "/tools")
LOGIN_TOKEN = os.environ.get("LOGIN_TOKEN", "/var/run/secrets/openbao/token")
ROLE = "sp-identity-dump-encrypt"  # the identity dump's role: it may encrypt with the key and nothing else
SEALED = "identity.db.sops"
KEEP = 7
# The copy is in memory once, and sops takes many times the registry's size while it encrypts. Measured with the pinned
# sops and no bound on it: up to 929 MiB for 64 MiB (killed in 3 runs of 6 at 60 MiB inside the pod's 1Gi), up to 571 MiB
# for 32 MiB. With the bound below, 32 MiB took at most 459 MiB (the whole container 508 MiB) in 12 runs. So a registry
# beyond LIMIT ends the run, instead of the pod's memory ending it. Measure again before raising it, the memory limit
# or the bound (cronjob.yaml).
LIMIT = 32 * 2**20
SOPS_MEMORY = "400MiB"  # GOMEMLIMIT of sops, a Go program: it collects garbage harder as it nears this. No hard limit.
TRIES = 20
PAUSE = float(os.environ.get("PAUSE", "3"))
SEEN = os.path.join(COPIES, ".registry-data")
STAMP = re.compile(r"[0-9]{8}T[0-9]{6}Z")
PLAIN_NAME = re.compile(r"[a-z_]{1,48}")  # a table's name is written out only if it can be no customer's identifier


class Fatal(Exception):
    pass


def too_large(size):
    return Fatal(f"the registry has {size} bytes, more than the {LIMIT} that this Job's memory is sized for")


PUBLISHED = []  # the copy of this run, once its directory has its final name


# What a volume says when it is full or refuses a write. Any other error of the system in the same steps (a program
# of the image that is missing, a name that is not there) is not the volume's, and is not said to be.
VOLUME_SAYS = frozenset((errno.ENOSPC, errno.EDQUOT, errno.EFBIG, errno.EROFS, errno.EACCES, errno.EPERM, errno.EIO,
                         errno.ESTALE))


@contextlib.contextmanager
def on_the_copies_volume():
    """A failure of the system while the copies' volume is written, said by the error's short name and with no path:
    as the volume's when the error is one that a full or unwritable volume gives, else as what it is."""
    try:
        yield
    except OSError as error:
        name = errno.errorcode.get(error.errno, type(error).__name__)
        if error.errno in VOLUME_SAYS:
            raise Fatal(f"the copies' volume is full or cannot be written ({name})") from None
        raise Fatal(f"a step of the copy failed in the system, and not for a full volume ({name})") from None


def say(text):
    print(text, flush=True)


def error_name(error):
    """SQLite's name of the error (SQLITE_BUSY), never its message."""
    return getattr(error, "sqlite_errorname", None) or type(error).__name__


def beside():
    """Is a journal, a write-ahead log or its index beside the registry? Then somebody has it open, or has left work."""
    return any(os.path.lexists(SOURCE + end) for end in ("-wal", "-shm", "-journal"))


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def state():
    """What the registry's file is at this moment: its identity, its size, its time and every byte."""
    st = os.stat(SOURCE)
    return st.st_ino, st.st_size, st.st_mtime_ns, sha256(SOURCE)


def online(query, target):
    """SQLite's online backup, all pages in ONE read transaction of a connection that cannot write. While the source is
    locked the backup waits and tries again by itself, without an end of its own, and no Python code runs meanwhile, so
    the handler of SIGTERM cannot either. The Job's deadline is the end, by SIGKILL after the grace period, without a
    FATAL line."""
    for name in (target, target + "-journal", target + "-wal", target + "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)
    with contextlib.closing(sqlite3.connect(f"file:{quote(SOURCE)}?{query}", uri=True, timeout=5)) as source, \
            contextlib.closing(sqlite3.connect(target)) as copy:
        source.backup(copy)


def snapshot(target):
    """A consistent copy of the live registry in `target`; returns how it was read.

    The registry is in WAL mode, and the site opens and closes it for each piece of work. So there are two states:
      * the site has it open, or left a log behind: `-wal` is there. A read-only connection reads the main file and the
        log as one snapshot. A reader in WAL mode holds back no writer; it only keeps a checkpoint from finishing.
        (In rollback mode it would hold a shared lock for the milliseconds of the copy, and a commit would wait for it.)
      * nobody has it open: the last close moved the log into the main file and removed it. SQLite cannot open such a
        file on a read-only mount, because it would have to make the log. Then the main file IS the registry, and it
        is read as an unchanging file, without a lock. That is safe only if nobody wrote meanwhile, so the file is
        compared before and after, byte for byte, and no log may have appeared.
    The site may come or go at any moment, so a failed attempt is tried again with the state as it then is."""
    last = "nothing was tried"
    for attempt in range(TRIES):
        if attempt:
            time.sleep(PAUSE)
        try:
            online("mode=ro", target)
            return "through a read-only connection"
        except sqlite3.Error as error:
            last = error_name(error)
        if beside():
            continue
        try:
            before = state()
            online("mode=ro&immutable=1", target)
            if not beside() and state() == before:
                return "as a file at rest"
            last = "the registry changed during the copy"
        except sqlite3.Error as error:
            last = error_name(error)
    raise Fatal(f"no consistent copy of the registry in {TRIES} attempts (the last: {last})")


def examine(path):
    """SQLite's own check of the copy, then {table: rows}. A name that could be an identifier is counted as (other)."""
    try:
        with contextlib.closing(sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)) as copy:
            found = copy.execute("PRAGMA integrity_check").fetchall()
            if found != [("ok",)]:
                raise Fatal(f"the copy does not pass SQLite's integrity check ({len(found)} findings)")
            tables = {}
            names = copy.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
            for (name,) in names.fetchall():
                quoted = name.replace('"', '""')
                rows = copy.execute(f'SELECT count(*) FROM "{quoted}"').fetchone()[0]
                key = name if PLAIN_NAME.fullmatch(name) else "(other)"
                tables[key] = tables.get(key, 0) + rows
    except sqlite3.Error as error:
        raise Fatal(f"SQLite cannot read the copy ({error_name(error)})") from None
    return dict(sorted(tables.items()))


def login():
    """A token of OpenBao's that lasts 30 minutes and may only encrypt. It is in this process and in sops's environment,
    and nowhere else: not in an argument, not in a file, not in the log."""
    run = subprocess.run([f"{TOOLS}/bao", "write", "-field=token", "auth/kubernetes/login", f"role={ROLE}",
                          f"jwt=@{LOGIN_TOKEN}"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, cwd="/")
    token = run.stdout.strip()
    if run.returncode or not token:
        raise Fatal(f"OpenBao gave no token (the login ended with {run.returncode})")
    return token


def seal(plain, sealed, key, escrow, token):
    """`plain`, encrypted, to `sealed`. This Job cannot open it again, so only the outside is checked: encrypted data,
    and exactly two wrapped keys, OpenBao's and the owner's."""
    env = {**os.environ, "VAULT_TOKEN": token, "VAULT_CACERT": os.environ.get("BAO_CACERT", ""),  # Vault's names
           "GOMEMLIMIT": SOPS_MEMORY}
    with open(plain, "rb") as source, open(sealed, "wb") as out:
        # cwd: sops looks for a .sops.yaml upwards from there, and / has none.
        run = subprocess.run([f"{TOOLS}/sops", "encrypt", "--hc-vault-transit", key, "--age", escrow, "--input-type",
                              "binary", "--output-type", "json", "--filename-override", "registry"],
                             stdin=source, stdout=out, stderr=subprocess.DEVNULL, env=env, cwd="/")
    if run.returncode:
        # sops's own words are not read. A volume that is full, or cannot be written, takes no more bytes from this
        # program either, and then that is the failure that is named.
        with open(sealed, "ab") as out:
            out.write(bytes(65536))
            out.flush()
            os.fsync(out.fileno())
        raise Fatal(f"sops ended with {run.returncode}")
    size = os.path.getsize(sealed)
    with open(sealed, "rb") as file:
        head = file.read(64)
        file.seek(max(0, size - 65536))
        tail = file.read()
    try:  # sops writes the data first and what it wrapped the key with last
        meta = json.loads(b"{" + tail[tail.rindex(b'"sops": {'):])["sops"]
        vault, age = meta.get("hc_vault") or [], meta.get("age") or []
        good = (re.match(rb'\{\s*"data": "ENC\[AES256_GCM,data:', head) is not None
                and not any(meta.get(other) for other in ("kms", "gcp_kms", "azure_kv", "pgp", "key_groups"))
                and [(one.get("key_name"), bool(one.get("enc"))) for one in vault] == [(key.rsplit("/", 1)[1], True)]
                and [(one.get("recipient"), bool(one.get("enc"))) for one in age] == [(escrow, True)])
    except (ValueError, AttributeError, TypeError):
        good = False
    if not good:
        raise Fatal("what sops wrote is not a sops file for OpenBao and the owner")


def complete():
    """The complete copies, oldest first."""
    return sorted(name for name in os.listdir(COPIES)
                  if STAMP.fullmatch(name) and os.path.isfile(os.path.join(COPIES, name, "COMPLETE")))


def write(path, text):
    """Readable by every user on purpose. The volume holds ciphertext and manifests only, and on NFS the pod that holds
    it for Velero, and Velero's own reader, may come as another user."""
    with open(path, "w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    os.chmod(path, 0o644)


def settle(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run():
    os.umask(0o077)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    say(f"=== registry copy {stamp} ===")
    key, escrow = os.environ["TRANSIT_KEY"], os.environ["ESCROW"]
    final = os.path.join(COPIES, stamp)
    if os.path.lexists(final):
        raise Fatal("a copy of this very second is there already")
    # What a killed run left, of this program's own names only.
    with on_the_copies_volume():
        for name in os.listdir(COPIES):
            left = os.path.join(COPIES, name)
            if name.startswith(".staging-") and os.path.isdir(left) and time.time() - os.stat(left).st_mtime > 8 * 3600:
                shutil.rmtree(left)
    plain = os.path.join(WORK, "registry.db")
    stage = None
    try:
        try:
            size = os.stat(SOURCE).st_size
        except OSError as error:
            raise Fatal(f"the registry cannot be read ({type(error).__name__})") from None
        if size > LIMIT:
            raise too_large(size)
        how = snapshot(plain)
        size = os.path.getsize(plain)
        if size > LIMIT:  # the copy holds the pages of the log too, which the main file's size does not count
            raise too_large(size)
        tables = examine(plain)
        say(f"    registry: {size} bytes, {len(tables)} tables, {sum(tables.values())} rows, read {how}")
        # A site that starts on a new, empty volume makes an EMPTY registry. Copied every night, it would push out
        # every copy that holds customers, each time as a success. So once a copy held a customer, a run that finds
        # none stops here, before anything is published or removed.
        holds = tables.get("customers", 0) > 0
        if os.path.exists(SEEN) and not holds:
            raise Fatal("this registry holds no customer, and earlier copies do")
        manifest = {"format": 1, "taken": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "read": how,
                    "plaintext": {"bytes": size, "sha256": sha256(plain)}}
        token = login()  # only now: nothing waits while the token runs out
        with on_the_copies_volume():
            stage = tempfile.mkdtemp(prefix=f".staging-{stamp}-", dir=COPIES)
            seal(plain, os.path.join(stage, SEALED), key, escrow, token)
            os.unlink(plain)
            os.chmod(os.path.join(stage, SEALED), 0o644)
            settle(os.path.join(stage, SEALED))
            manifest["ciphertext"] = {"file": SEALED, "bytes": os.path.getsize(os.path.join(stage, SEALED)),
                                      "sha256": sha256(os.path.join(stage, SEALED))}
            manifest["tables"] = tables
            write(os.path.join(stage, "MANIFEST.json"), json.dumps(manifest, indent=2) + "\n")
            write(os.path.join(stage, "SHA256SUMS"), "".join(  # as sha256sum writes it, for `sha256sum -c`
                f"{sha256(os.path.join(stage, name))}  ./{name}\n" for name in ("MANIFEST.json", SEALED)))
            say(f"    encrypted: {manifest['ciphertext']['bytes']} bytes")
            # Publish: the marker, then one rename.
            write(os.path.join(stage, "COMPLETE"), manifest["taken"] + "\n")
            os.chmod(stage, 0o755)
            settle(stage)
            os.rename(stage, final)
            stage = None
            PUBLISHED.append(final)
            if holds and not os.path.exists(SEEN):  # before the removal. The runbook says when this file may go.
                write(SEEN, stamp + "\n")
            settle(COPIES)
    finally:
        for name in (plain, plain + "-journal", plain + "-wal", plain + "-shm"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name)
        if stage:
            shutil.rmtree(stage, ignore_errors=True)
    # Only now, and only complete copies count and go. The rename lets the sweep above finish a removal that was killed.
    with on_the_copies_volume():
        for old in complete()[:-KEEP]:
            say(f"    removing {old}")
            gone = os.path.join(COPIES, f".staging-old-{old}")
            os.rename(os.path.join(COPIES, old), gone)
            shutil.rmtree(gone)
        settle(COPIES)
    say(f"COPY_OK {final}")


def outcome():
    if PUBLISHED:
        return f"{PUBLISHED[0]} is published and complete, the older copies were not all removed"
    return "nothing published, nothing removed"


def ended(*_):
    raise Fatal("ended from outside by SIGTERM (the Job's deadline, or a drain)")


def main():
    try:
        signal.signal(signal.SIGTERM, ended)  # the staging directory goes on the way out
        run()
    except Fatal as fatal:
        say(f"FATAL: {fatal}: {outcome()}")
        return 1
    except Exception as error:  # no traceback: a message of SQLite's or a path could name what must not be logged
        line = error.__traceback__
        while line.tb_next:
            line = line.tb_next
        say(f"FATAL: {error_name(error)} at line {line.tb_lineno}: {outcome()}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
