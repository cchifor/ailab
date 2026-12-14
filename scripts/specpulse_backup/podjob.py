"""Jobs that run INSIDE the copy pod (backup) or the drill pod's `verify` container, shipped there as a tar of the modules
into memory-backed scratch and run with `python -I /scratch/tools/podjob.py <job> ...`. stdlib only. Never prints a path.

  tar <root>                        GNU tar of the volume contents, framed by the pass-through (SPDIGEST on stderr)
  inventory <control> <customers>   JSON: the audited roots, the alias check, and the tree inventories (stdout)
  audit <root>...                   JSON: effective mount flags and root owner/mode of each root
  describe <control> <customers>    JSON: baseline facts from a DISPOSABLE COPY made in /scratch (the source is never opened)
"""
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import inventory  # noqa: E402
import passthru  # noqa: E402
import verify  # noqa: E402

TAR = ["tar", "--numeric-owner", "-p", "--xattrs", "--acls", "--sparse", "--exclude=./lost+found"]


def job_tar(root):
    proc = subprocess.Popen(TAR + ["-C", root, "-cf", "-", "."], stdout=subprocess.PIPE)
    rc = passthru.run(proc.stdout, sys.stdout.buffer, os.fdopen(2, "wb", closefd=False))
    tar_rc = proc.wait()
    # A tar that failed must not leave a valid-looking frame behind: the workstation also sees our exit status.
    return rc or (3 if tar_rc else 0)


def roots_audit(path):
    st = os.lstat(path)
    return {"mode": stat.S_IMODE(st.st_mode), "setgid": bool(st.st_mode & stat.S_ISGID), "u": st.st_uid, "g": st.st_gid}


def workspace_dbs(customers):
    ws = os.path.join(customers, "workspaces")
    if not os.path.isdir(ws) or os.path.islink(ws):
        return []
    return ["workspaces/%s/app.db" % d for d in sorted(os.listdir(ws)) if os.path.lexists(os.path.join(ws, d, "app.db"))]


def mount_flags(path, mountinfo="/proc/self/mountinfo"):
    """Effective flags of the mount at `path`, from inside the pod: writes fail when EITHER the per-mount or the superblock
    options say ro (a readOnly volume is a read-only bind of a read-write filesystem)."""
    best = None
    with open(mountinfo) as f:
        for line in f:
            left, _, right = line.partition(" - ")
            fields, rest = left.split(), right.split()
            if len(fields) >= 6 and fields[4] == path:
                best = {"ro": "ro" in fields[5].split(",") or "ro" in (rest[2].split(",") if len(rest) > 2 else [])}
    return best


def job_audit(*roots):
    """Before any read and again before publication: effective read-only mounts and unchanged root owners and modes."""
    json.dump({r: {"mount": mount_flags(r), "root": roots_audit(r)} for r in roots}, sys.stdout)
    return 0


def job_inventory(control, customers):
    dbs_c = ["identity.db"]
    dbs_d = workspace_dbs(customers)
    out = {
        "roots": {"control": roots_audit(control), "customers": roots_audit(customers)},
        "alias": inventory.alias_violations(control, dbs_c) + inventory.alias_violations(customers, dbs_d),
        "inventory": {"control": inventory.inventory(control), "customers": inventory.inventory(customers)},
        "dbs": [verify.IDENTITY] + ["customers/" + d for d in dbs_d],
    }
    json.dump(out, sys.stdout)
    return 0


DISPOSABLE = pathlib.Path("/scratch/disposable")


def job_describe(control, customers):
    disp = DISPOSABLE
    shutil.rmtree(disp, ignore_errors=True)
    result = {}
    sources = [("control/identity.db", control, "identity.db")] + [
        ("customers/" + d, customers, d) for d in workspace_dbs(customers)]
    for key, root, rel in sources:
        dst = disp / key
        dst.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("",) + inventory.SIDECARS:
            src = os.path.join(root, rel + suffix)
            if os.path.lexists(src):
                shutil.copyfile(src, str(dst) + suffix, follow_symlinks=False)  # a copy; the source is only read
        result[key] = verify.describe_db(dst)
        if key != "control/identity.db":  # identity.db is reopened below; every other copy goes NOW (the scratch is small)
            for suffix in ("",) + inventory.SIDECARS:
                pathlib.Path(str(dst) + suffix).unlink(missing_ok=True)
    # The registry says which workspaces must exist; one already missing at capture is refused here, not baselined away.
    conn = verify._open(disp / "control/identity.db")
    try:
        expected = verify.provisioned(conn)
    finally:
        conn.close()
    shutil.rmtree(disp, ignore_errors=True)
    missing = [c for c in expected if "customers/workspaces/%s/app.db" % c not in result]
    json.dump({"dbs": result, "expected_workspaces": expected, "missing_workspaces": len(missing)}, sys.stdout)
    return 0


if __name__ == "__main__":
    job, args = sys.argv[1], sys.argv[2:]
    try:
        sys.exit({"tar": job_tar, "inventory": job_inventory, "describe": job_describe, "audit": job_audit}[job](*args))
    except Exception:  # noqa: BLE001 - only a code leaves
        sys.stderr.write("podjob failed: %s\n" % job)
        sys.exit(1)
