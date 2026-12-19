"""Publish a complete reviewer scrape by atomic rename. Failure leaves the previous timestamp aging."""

import http.client
import os
from pathlib import Path
import re
import tempfile
import time


TEXTFILE = Path("/var/lib/prometheus/node-exporter/reviewer.prom")
TIMESTAMP = "reviewer_export_timestamp_seconds"
# The package emits labelled samples without explicit sample timestamps.
LABEL = r'[a-zA-Z_]\w*="(?:[^"\\]|\\[n"\\])*"'
SAMPLE = re.compile(r"(reviewer_\w+)\{" + LABEL + r"(?:," + LABEL + r")*\} -?\d+(?:\.\d+)?(?:e[+-]?\d+)?")


def scrape():
    conn = http.client.HTTPConnection("127.0.0.1", 8478, timeout=10)
    try:
        conn.request("GET", "/metrics")
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"reviewer metrics HTTP {response.status}")
        body = response.read().decode("utf-8")
    finally:
        conn.close()

    lines = []
    families = set()
    for line in body.split("\n"):
        if line.startswith("reviewer_"):
            sample = SAMPLE.fullmatch(line)
            if not sample or sample[1] == TIMESTAMP:
                raise ValueError("invalid reviewer sample")
            families.add(sample[1])
        elif not line.startswith(("# HELP reviewer_", "# TYPE reviewer_")):
            continue
        lines.append(line)
    # v0.3.0 emits both families even before the first successful listing.
    if not body.endswith("\n") or not {"reviewer_up", "reviewer_discovery_age_seconds"} <= families:
        raise ValueError("incomplete reviewer metrics")
    lines.extend([f"# HELP {TIMESTAMP} Unix time of the last successful reviewer export.",
                  f"# TYPE {TIMESTAMP} gauge", f"{TIMESTAMP} {int(time.time())}"])
    return "\n".join(lines) + "\n"


def export(path):
    data = scrape()
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    try:
        with tmp:
            tmp.write(data)
            os.fchmod(tmp.fileno(), 0o644)
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    export(TEXTFILE)
