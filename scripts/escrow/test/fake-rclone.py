"""rclone stub for selftest.py only: `gdrive:PATH` maps to FAKE_DRIVE/PATH on local disk.
FAKE_FAIL_MOVE=NAME makes the first moveto of NAME fail once (an interrupted move)."""
import os, sys

root = os.environ["FAKE_DRIVE"]
a = [x for x in sys.argv[1:] if not x.startswith("--") and x != "3"]  # drop flags such as --retries 3 / --long


def p(remote):
    assert remote.startswith("gdrive:"), remote
    return os.path.join(root, remote[len("gdrive:"):])


cmd = a[0]
if cmd == "listremotes":
    print("gdrive: drive")
elif cmd == "cat":
    f = p(a[1])
    if not os.path.isfile(f):
        print("Failed to cat: directory not found", file=sys.stderr)
        sys.exit(3)
    sys.stdout.buffer.write(open(f, "rb").read())
elif cmd == "rcat":
    f = p(a[1])
    os.makedirs(os.path.dirname(f), exist_ok=True)
    with open(f, "wb") as o:
        o.write(sys.stdin.buffer.read())
elif cmd == "moveto":
    s, d = p(a[1]), p(a[2])
    marker = os.path.join(root, ".failed-once-" + os.path.basename(s))
    if os.environ.get("FAKE_FAIL_MOVE") == os.path.basename(s) and not os.path.exists(marker):
        open(marker, "w").close()
        sys.exit(1)
    if not os.path.isfile(s):
        sys.exit(3)
    os.makedirs(os.path.dirname(d), exist_ok=True)
    os.replace(s, d)
elif cmd == "lsf":
    d = p(a[1])
    if not os.path.isdir(d):
        sys.exit(3)
    for n in sorted(os.listdir(d)):
        if os.path.isfile(os.path.join(d, n)) and not n.startswith("."):
            print(n)
elif cmd == "lsl":
    d = p(a[1])
    for dp, _, fs in os.walk(d):
        for n in sorted(fs):
            if not n.startswith("."):
                print(f"{os.path.getsize(os.path.join(dp, n)):>9} {os.path.relpath(os.path.join(dp, n), d)}")
else:
    sys.exit(f"fake rclone: unsupported {cmd}")
