#!/usr/bin/env python3
"""Round 8 of #2639 (2026-12-23, the run host's RAM defect): clone.py's mkstage, empty and busy; status's before/ and
rollback-temp fields; runs-collect.py's modes. usage: python3 -I test_guards.py <dir of clone.py, runs-collect.py>
(python:3.12-slim, or dsh; busy reads this container's /proc, and a process of another session that it cannot read
counts as running, by design)."""
import os
import subprocess
import sys
import tempfile
import time

D = sys.argv[1]
REALM = "sp-1c3d4381c297bf3674e8a2b798ff3e5c"
fails = []


def check(cond, name, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(detail) if detail else ""))
    cond or fails.append(name)


def clone(root, *args):
    r = subprocess.run([sys.executable, os.path.join(D, "clone.py"), *args], capture_output=True,
                       env={**os.environ, "CLONE_ROOT": root})
    return r.returncode, (r.stdout + r.stderr).decode()


with tempfile.TemporaryDirectory() as root:
    data = os.path.join(root, "data")
    ws = os.path.join(data, "workspaces", REALM)
    os.makedirs(ws)
    stage = os.path.join(data, ".clone-20261223T180000Z")
    # mkstage
    rc, out = clone(root, "mkstage", stage)
    check(rc == 0 and "stage made" in out and os.stat(stage).st_mode & 0o777 == 0o700, "mkstage makes a private stage", out.strip())
    rc, out = clone(root, "mkstage", stage)
    check(rc == 2 and "stage exists" in out, "mkstage refuses an existing stage", out.strip())
    rc, out = clone(root, "mkstage", os.path.join(data, ".clone-2026122T180000Z"))
    check(rc == 2 and "stage path" in out, "mkstage refuses a path that is not a stage", out.strip())
    # empty
    rc, out = clone(root, "empty", stage)
    check(rc == 0 and "stage empty" in out, "empty passes on an empty stage", out.strip())
    for where, name in (("in", os.path.join(stage, "ctaged.db")), ("beside", stage + "?staged.db")):
        open(name, "wb").close()
        rc, out = clone(root, "empty", stage)
        check(rc == 2 and os.path.basename(name) in out, f"empty refuses a file {where} the stage", out.strip())
        os.unlink(name)
    os.mkdir(os.path.join(data, ".clone-20261220T223600Z"), 0o700)
    rc, out = clone(root, "empty", stage)
    check(rc == 0, "empty ignores another STAMP's stage", out.strip())
    # status: before/ and the rollback temp
    open(os.path.join(ws, "app.db"), "wb").write(b"x")
    rc, out = clone(root, "status", stage)
    check(rc == 0 and out.strip().endswith("| before/ no | rollback temp no"), "status: no before/, no rollback temp", out.strip())
    os.mkdir(os.path.join(stage, "before"), 0o700)
    open(os.path.join(ws, ".app.db.rollback"), "wb").close()
    rc, out = clone(root, "status", stage)
    check(rc == 0 and out.strip().endswith("| before/ yes | rollback temp yes"), "status: before/ and the rollback temp", out.strip())
    # busy
    rc, out = clone(root, "busy")
    check(rc == 0 and out.strip().endswith("idle"), "busy: idle", out.strip())
    held = os.path.join(stage, "staged.db")
    procs = {
        "under BOOT": [sys.executable, "-c", "def _boot():\n    pass\nimport time; time.sleep(30)", "0" * 64, "install", "x"],
        # no grandchild: a killed sh would leave its sleep to pid 1, which on dsh never reaps it (a zombie for good)
        "naming a stage path": [sys.executable, "-c", "import time; time.sleep(30)", held],
        "holding a stage file open": [sys.executable, "-c", "import os, time; f = open(os.environ['HELD'], 'wb'); time.sleep(30)"],
    }
    for name, argv in procs.items():
        p = subprocess.Popen(argv, env={**os.environ, "HELD": held})
        time.sleep(1.0)
        rc, out = clone(root, "busy")
        p.kill()
        p.wait()
        want = f"busy pid {p.pid}" + (" install" if name == "under BOOT" else "")
        check(rc == 2 and want in out, f"busy sees a process {name}", out.strip()[:150])
    os.path.exists(held) and os.unlink(held)
    rc, out = clone(root, "busy")
    check(rc == 0 and out.strip().endswith("idle"), "busy: idle again", out.strip()[:150])
    # a zombie: this test's own child, ended and not yet reaped. A regression test only when not root, as dsh (uid 1000)
    # and the app (uid 10001) run: the kernel gives a zombie's fd directory to root, so root can read it
    z = subprocess.Popen(["true"])
    for _ in range(50):
        time.sleep(0.1)
        if open(f"/proc/{z.pid}/stat", "rb").read().rsplit(b")", 1)[-1].split()[:1] == [b"Z"]:
            break
    zombie = open(f"/proc/{z.pid}/stat", "rb").read().rsplit(b")", 1)[-1].split()[:1] == [b"Z"]
    rc, out = clone(root, "busy")
    z.wait()
    check(zombie and rc == 0 and out.strip().endswith("idle"), "busy: a zombie has ended, it is skipped", out.strip()[:150])
    # a zombie leader whose other thread still runs (the main thread left through pthread_exit): running, as root too
    code = ("import ctypes, threading, time; threading.Thread(target=time.sleep, args=(30,)).start(); time.sleep(0.2); "
            "ctypes.CDLL(None).pthread_exit(None)")
    zl = subprocess.Popen([sys.executable, "-c", code])
    for _ in range(50):
        time.sleep(0.1)
        f = open(f"/proc/{zl.pid}/stat", "rb").read().rsplit(b")", 1)[-1].split()
        if f[0] == b"Z":
            break
    leader = f[0] == b"Z" and int(f[17]) > 1
    rc, out = clone(root, "busy")
    zl.kill()
    zl.wait()
    check(leader and rc == 2 and f"busy pid {zl.pid} (a zombie leader with live threads)" in out,
          "busy: a zombie leader with a live thread counts as running", out.strip()[:150])

# runs-collect.py: only live and immutable; anything else refuses before opening anything
rc_py = os.path.join(D, "runs-collect.py")
for args in (["life", "/nonexistent.db"], ["Live", "/nonexistent.db"], ["immutable"], ["live", "/x.db", "extra"]):
    r = subprocess.run([sys.executable, "-", *args], stdin=open(rc_py, "rb"), capture_output=True)
    check(r.returncode == 1 and r.stderr.startswith(b"REFUSE") and not r.stdout, f"runs-collect refuses {args}", r.stderr.decode().strip())
print("ALL PASS" if not fails else f"FAILED: {fails}")
sys.exit(1 if fails else 0)
