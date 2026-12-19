"""kubectl stub for selftest.py only. Never used against a cluster.
  get secret NAME -o json        -> dummy Secret data with every key escrow_common.SECRETS requires
  exec ... -c openbao -- sh -c   -> reads the token line on stdin, writes a synthetic raft snapshot (FAKE_SNAP picks a
                                    good one or a broken variant)
  exec ... -c rclone  -- sh -c C -> runs C in bash with the fake rclone first on PATH and /config/rclone.conf remapped
  apply / wait / delete          -> succeed (apply drains stdin)
"""
import base64, gzip, hashlib, io, json, os, subprocess, sys, tarfile

sys.path.insert(0, "/tools")
from escrow_common import SECRETS  # noqa: E402

a = sys.argv[1:]
verb = next(x for x in a if x in ("get", "exec", "apply", "wait", "delete"))


def snapshot(kind):
    files = {"meta.json": b'{"index":1}', "state.bin": os.urandom(256), "SHA256SUMS.sealed": b"sealed"}
    sums = "".join(f"{hashlib.sha256(files[n]).hexdigest()}  {n}\n" for n in ("meta.json", "state.bin"))
    files["SHA256SUMS"] = b"" if kind == "emptysums" else sums.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for n, b in files.items():
            ti = tarfile.TarInfo(n)
            ti.size = len(b)
            t.addfile(ti, io.BytesIO(b))
    b = buf.getvalue()
    return b[:-8] if kind == "truncated" else b


if verb == "get":
    name = a[a.index("secret") + 1]
    ref = next(r for r in SECRETS if r.endswith("/" + name))
    data = {k: base64.b64encode(f"dummy-{k}".encode()).decode() for k in SECRETS[ref]}
    print(json.dumps({"data": data}))
elif verb == "exec":
    cmd = a[-1]
    container = a[a.index("-c") + 1]
    if container == "openbao":
        sys.stdin.buffer.readline()
        sys.stdout.buffer.write(snapshot(os.environ.get("FAKE_SNAP", "good")))
    else:
        cmd = cmd.replace("/config/rclone.conf", os.environ["FAKE_RCLONE_CONF"])
        env = {**os.environ, "PATH": os.environ["FAKE_BIN"] + ":" + os.environ["PATH"]}
        sys.exit(subprocess.run(["bash", "-c", cmd], env=env).returncode)
elif verb == "apply":
    sys.stdin.buffer.read()
