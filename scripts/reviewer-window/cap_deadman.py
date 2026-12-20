"""Sound a local alarm if a remote watch log stops advancing. Run on the backup machine."""
import argparse
import math
import os
import select
import sys
import time

# Two seconds beyond each watcher's deadline for clock skew and transport.
LIMITS = {"keys": 11, "prom": 14}
FINAL = {"keys": "DRAINED both hosts, end of window", "prom": "FINAL post-drain scrape"}


def monitor(source):
    limit = LIMITS[source]
    last = 0
    deadline = time.time() + limit
    pending = b""
    while True:
        wait = deadline - time.time()
        if wait <= 0 or not select.select([0], [], [], wait)[0]:
            raise TimeoutError
        data = os.read(0, 8192)
        if not data or time.time() >= deadline:
            raise TimeoutError
        *lines, pending = (pending + data).split(b"\n")
        if len(pending) > 65536:
            raise ValueError
        for line in lines:
            text = line.decode().lstrip("\a")
            if text.startswith("TRIP"):
                raise RuntimeError
            if last and text == FINAL[source]:
                print(source, "final marker received, verify handoff and exit status", flush=True)
                return
            if text.startswith("HEARTBEAT"):
                _, name, stamp, *_ = text.split()
                at = float(stamp)
                if (name != source or not math.isfinite(at) or at <= last
                        or not -2 <= time.time() - at < limit):
                    raise ValueError
                last = at
                deadline = min(at, time.time()) + limit
                print(source, "heartbeat", stamp, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=LIMITS)
    args = parser.parse_args()
    try:
        monitor(args.source)
    except (Exception, KeyboardInterrupt):
        print("\a\a\aTRIP", args.source, "watcher lost or tripped. STOP BOTH HOSTS NOW",
              file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
