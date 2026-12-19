"""Publish a complete reviewer scrape by atomic rename. Failure leaves the previous timestamp aging."""

import http.client
import os
from pathlib import Path
import re
import sys
import tempfile
import time


TEXTFILE = Path("/var/lib/prometheus/node-exporter/reviewer.prom")
TIMESTAMP = "reviewer_export_timestamp_seconds"
# The textfile collector rejects explicit sample timestamps. Leave optional
# families' labels opaque, but require one Prometheus value per sample.
VALUE = r"(?:NaN|[+-]?(?:Inf|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?))"
SAMPLE = re.compile(r"(reviewer_[\w:]+)(?:\{(.*)\})?[ \t]+" + VALUE + r"[ \t]*", re.ASCII)
LABEL = re.compile(r'\s*([a-zA-Z_]\w*)\s*=\s*"((?:[^"\\]|\\[n"\\])*)"\s*(?:,|$)', re.ASCII)


def required_labels(raw):
    labels = {}
    pos = 0
    while pos < len(raw):
        match = LABEL.match(raw, pos)
        if not match or match[1] in labels:
            raise ValueError("invalid reviewer labels")
        labels[match[1]] = match[2]
        pos = match.end()
    return labels


def scrape(expected_repos):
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
    up = False
    discovered = set()
    for line in body.split("\n"):
        if line.startswith("reviewer_"):
            sample = SAMPLE.fullmatch(line)
            if not sample or sample[1] == TIMESTAMP:
                raise ValueError("invalid reviewer sample")
            if sample[1] in ("reviewer_up", "reviewer_discovery_age_seconds"):
                labels = required_labels((sample[2] or "").strip())
                if sample[1] == "reviewer_up":
                    up = True
                else:
                    repo = labels.get("repo")
                    if labels.get("forge") != "gitea" or not repo or repo in discovered:
                        raise ValueError("invalid reviewer discovery repository")
                    discovered.add(repo)
        elif not line.startswith(("# HELP reviewer_", "# TYPE reviewer_")):
            continue
        lines.append(line)
    # v0.3.0 emits both families even before the first successful listing.
    if not body.endswith("\n") or not up or not discovered or discovered != set(expected_repos):
        raise ValueError("incomplete reviewer metrics")
    lines.extend([f"# HELP {TIMESTAMP} Unix time of the last successful reviewer export.",
                  f"# TYPE {TIMESTAMP} gauge", f"{TIMESTAMP} {int(time.time())}"])
    return "\n".join(lines) + "\n"


def export(path, expected_repos):
    data = scrape(expected_repos)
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
    export(TEXTFILE, sys.argv[1:])
