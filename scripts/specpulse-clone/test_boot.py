#!/usr/bin/env python3
"""run.sh's BOOT (2026-12-23, the run host's RAM defect): the pins equal the files, a script runs only at its pinned
digest, and it runs exactly as `python -` would. usage: python3 -I test_boot.py <dir of run.sh, clone.py, runs-collect.py>
"""
import hashlib
import os
import re
import subprocess
import sys
import tempfile

D = sys.argv[1]
RUN = open(os.path.join(D, "run.sh"), encoding="utf-8").read()
fails = []


def check(cond, name, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(detail) if detail else ""))
    cond or fails.append(name)


def sha(p):
    return hashlib.sha256(open(os.path.join(D, p), "rb").read()).hexdigest()


pins = dict(re.findall(r"^(CLONE_SHA256|COLLECT_SHA256|COMPARE_SHA256)=([0-9a-f]{64})$", RUN, re.M))
check(pins.get("CLONE_SHA256") == sha("clone.py"), "pin: CLONE_SHA256 is clone.py's sha256", pins.get("CLONE_SHA256"))
check(pins.get("COLLECT_SHA256") == sha("runs-collect.py"), "pin: COLLECT_SHA256 is runs-collect.py's sha256")
check(pins.get("COMPARE_SHA256") == sha("runs-compare.py"), "pin: COMPARE_SHA256 is runs-compare.py's sha256")
m = re.search(r"^BOOT='(.*?)'$", RUN, re.M | re.S)
check(bool(m) and "'" not in m.group(1), "BOOT is one single-quoted block")
BOOT = m.group(1)
py = [l for l in RUN.splitlines() if l.startswith("py() {")]
check(len(py) == 1 and 'python -c "$BOOT" "$CLONE_SHA256" "$@" < "$D/clone.py"' in py[0], "py() runs clone.py through BOOT")
rc = [l for l in RUN.splitlines() if l.startswith("rc() {")]
check(len(rc) == 1 and 'python -c "$BOOT" "$COLLECT_SHA256" "$@" < "$D/runs-collect.py"' in rc[0],
      "rc() runs runs-collect.py through BOOT")
# 2026-12-23 (round 8): every exec that streams stdin into a pod is py(), rc() or the transfer's receiver, and no other
# line runs inline code in a pod (the stage is made by clone.py mkstage)
lines = RUN.splitlines()
allowed = py[:1] + rc[:1]
streams = [l for l in lines if re.search(r"\bexec -i\b", l)]
recv = [l for l in streams if "-- sh -c \"umask 077 && cat > '$STAGE/staged.db'\"" in l]
check(len(recv) == 1 and sorted(streams) == sorted(allowed + recv), "only py(), rc() and the receiver stream stdin into a pod", len(streams))
inline = [l for l in lines if re.search(r"-- (python[0-9.]*|sh|bash|env)\s(.*\s)?-c\s", l) and l not in allowed + recv]
check(not inline, "no other inline code runs in a pod", inline)

PROBE = (b"import sys\n"
         b"print(repr(globals().get('__file__')), sys.argv, __name__, sorted(k for k in globals() if not k.startswith('__')))\n"
         b"open(sys.argv[1], 'w').write('ran')\n"
         b"sys.exit(int(sys.argv[2]))\n")
PSHA = hashlib.sha256(PROBE).hexdigest()


def boot(script, pin, *args):
    return subprocess.run([sys.executable, "-c", BOOT, pin, *args], input=script, capture_output=True)


def plain(script, *args):
    return subprocess.run([sys.executable, "-", *args], input=script, capture_output=True)


with tempfile.TemporaryDirectory() as t:
    a, b = os.path.join(t, "a"), os.path.join(t, "b")
    r1, r2 = boot(PROBE, PSHA, a, "3"), plain(PROBE, b, "3")
    check(r1.returncode == 3 and r2.returncode == 3, "the script's exit code passes through", (r1.returncode, r2.returncode))
    o1, o2 = r1.stdout.decode().replace(a, "P"), r2.stdout.decode().replace(b, "P")
    check(o1 == o2 and o1.startswith("'<stdin>' ['-', 'P', '3'] __main__ ['sys']"), "globals, argv, __name__, __file__ as python -", o1.strip())
    check(open(a).read() == "ran", "a matching script runs")
    c = os.path.join(t, "c")
    r = boot(PROBE, "0" * 64, c, "0")
    check(r.returncode == 1 and b"REFUSE streamed script sha256 " + PSHA.encode() in r.stderr and not os.path.exists(c),
          "a wrong pin refuses, and the script does not run", r.stderr.decode().strip()[:90])
    for i in range(0, len(PROBE), 7):  # one bit 4 flipped (the defect's pattern), at every 7th byte
        bad = bytearray(PROBE); bad[i] ^= 0x10
        d = os.path.join(t, f"d{i}")
        r = boot(bytes(bad), PSHA, d, "0")
        if r.returncode != 1 or os.path.exists(d):
            check(False, f"a flipped bit at byte {i} refuses"); break
    else:
        check(True, "a flipped bit 4 at every 7th byte refuses, and nothing runs", len(range(0, len(PROBE), 7)))
    # clone.py through BOOT: its own refusal path and its error path (which reads __file__) work as under python -
    clone = open(os.path.join(D, "clone.py"), "rb").read()
    r = boot(clone, sha("clone.py"), "no-such-command")
    check(r.returncode == 1 and b"ERROR: KeyError at clone.py line" in r.stdout, "clone.py's error path under BOOT", r.stdout.decode().strip())
print("ALL PASS" if not fails else f"FAILED: {fails}")
sys.exit(1 if fails else 0)
