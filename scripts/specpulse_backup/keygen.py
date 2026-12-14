"""Runs inside the network-disabled keygen container: generate one age keypair with `age-keygen`, write the PUBLIC key to
stderr and the private identity to stdout. Nothing touches disk and nothing is logged (the container has no log driver)."""
import re
import subprocess
import sys


def main():
    out = subprocess.run(["age-keygen"], capture_output=True, check=True)
    identity = out.stdout.decode()
    pub = re.search(r"^# public key: (age1[a-z0-9]{58})$", identity, re.M)
    if not pub:
        return 1
    sys.stderr.write("public recipient: %s\n" % pub.group(1))
    sys.stdout.write(identity)
    return 0


if __name__ == "__main__":
    sys.exit(main())
