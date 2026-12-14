"""Filename-safe inventory of a directory tree, and the alias check for SQLite files. stdlib only (`python -I`).

Never prints a path. `inventory(root)` returns a list of dicts; callers store it inside the encrypted manifest.
Directory sizes are not recorded (st_size of a directory differs between Trident and tmpfs for identical trees).
"""
import hashlib
import os
import stat

SKIP_TOP = {"lost+found"}


def _hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(1 << 20)
            if not block:
                return h.hexdigest()
            h.update(block)


def inventory(root):
    out = []
    root = str(root)
    for cur, dirs, files in os.walk(root, followlinks=False):
        rel_cur = os.path.relpath(cur, root)
        if rel_cur == ".":
            dirs[:] = sorted(d for d in dirs if d not in SKIP_TOP)
        else:
            dirs.sort()
        for name in sorted(dirs + files):
            full = os.path.join(cur, name)
            rel = os.path.relpath(full, root)
            st = os.lstat(full)
            entry = {"p": rel, "m": stat.S_IMODE(st.st_mode), "u": st.st_uid, "g": st.st_gid}
            try:  # extended attributes (POSIX ACLs are system.posix_acl_* xattrs): recorded by NAME, compared after restore
                entry["x"] = sorted(os.listxattr(full, follow_symlinks=False))
            except (OSError, AttributeError):
                entry["x"] = []
            if stat.S_ISDIR(st.st_mode):
                entry["t"] = "d"
            elif stat.S_ISLNK(st.st_mode):
                entry["t"], entry["l"] = "l", os.readlink(full)
            elif stat.S_ISREG(st.st_mode):
                entry["t"], entry["s"], entry["h"] = "f", st.st_size, _hash(full)
                if st.st_nlink > 1:
                    entry["t"] = "x"  # a hard link: GNU tar would encode a hard-link member, which the drill rejects
            else:
                entry["t"] = "x"  # special file: the capture refuses these
            out.append(entry)
    return out


SIDECARS = ("-wal", "-shm", "-journal")


def alias_violations(root, dbs):
    """Codes for each database (path relative to root) or sidecar that is not a regular, unaliased file under real parents.

    A db may be absent only where the caller already decided so; a missing sidecar is normal.
    """
    bad = []
    root = str(root)
    for rel in dbs:
        parts = rel.split("/")
        cur = root
        for part in parts[:-1]:
            cur = os.path.join(cur, part)
            try:
                if stat.S_ISLNK(os.lstat(cur).st_mode):
                    bad.append("linked-parent")
                    break
            except OSError:
                bad.append("missing-parent")
                break
        else:
            for suffix in ("",) + SIDECARS:
                full = os.path.join(root, rel + suffix)
                try:
                    st = os.lstat(full)
                except FileNotFoundError:
                    if suffix == "":
                        bad.append("missing-db")
                    continue
                if not stat.S_ISREG(st.st_mode):
                    bad.append("not-regular" if suffix else "db-not-regular")
                elif st.st_nlink != 1:
                    bad.append("hard-link-alias")
    return bad
