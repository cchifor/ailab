"""Always signal the attended terminal before copying a trip to the log."""
import os
import sys
from contextlib import suppress


def trip(message):
    for stream in (sys.stderr, sys.stdout):
        try:
            print("\aTRIP", message, file=stream, flush=True)
        except (OSError, ValueError):
            # Python retries a buffered flush on shutdown. A broken pipe
            # there replaces the intended trip status with exit code 120.
            if stream is sys.__stdout__ or stream is sys.__stderr__:
                with suppress(OSError, ValueError), open(os.devnull, "w") as sink:
                    os.dup2(sink.fileno(), stream.fileno())
    return 2
