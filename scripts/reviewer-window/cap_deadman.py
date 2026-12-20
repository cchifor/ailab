"""Sound a local alarm if a remote watch log stops advancing. Supervise the backup from another machine."""
import argparse
import math
import os
import select
import sys
import time

from cap_alarm import trip
from cap_controls import MARKERS, advance

# Two seconds beyond each watcher's deadline for clock skew and transport.
LIMITS = {"keys": 11, "prom": 14}
FINAL = {"keys": "DRAINED both hosts, end of window", "prom": "FINAL post-drain scrape"}


def monitor(source, supervise=False):
    limit = LIMITS[source]
    index = 0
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
            if supervise:
                if not text.startswith("ACK "):
                    raise ValueError
                text = text.removeprefix("ACK ")
            if text == FINAL[source]:
                if index != len(MARKERS):
                    raise ValueError
                print("\aFINAL", source, "verify handoff and exit status", file=sys.stderr, flush=True)
                if not supervise:
                    print("ACK", text, flush=True)
                return
            if text.startswith("HEARTBEAT"):
                _, name, stamp, phase = text.split()
                if phase == "stopped":
                    if not index or MARKERS[index - 1] not in ("legacy.drained", "hold.drained"):
                        raise ValueError
                else:
                    index = advance(index, 0 if phase == "legacy" else MARKERS.index(phase) + 1)
                at = float(stamp)
                if (name != source or not math.isfinite(at) or at <= last
                        or not -2 <= time.time() - at < limit):
                    raise ValueError
                last = at
                deadline = min(at, time.time()) + limit
                # Preserve the source timestamp so relaying an ACK never
                # gives an old heartbeat a second timeout period.
                print("VERIFIED" if supervise else "ACK", text, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=LIMITS)
    parser.add_argument("--supervise", action="store_true", help="require the backup deadman's ACK stream")
    args = parser.parse_args()
    try:
        monitor(args.source, args.supervise)
    except (Exception, KeyboardInterrupt):
        role = "backup deadman" if args.supervise else "watcher"
        return trip(f"{args.source} {role} lost or tripped. STOP BOTH HOSTS NOW")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
