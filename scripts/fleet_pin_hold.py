#!/usr/bin/env python3
"""The W8 fleet-pin hold (platform PCO-07 / W8-A3, record ailab#2191), applied by scripts/gitea-owner-merge.sh.

The state is scripts/owner-ops/w8-fleet-pin-hold.json as it is on ailab `main`, never a local checkout's copy.
"armed" and "released" change nothing. While it is "active", a cchifor/platform PR is refused when it changes or
adds an ailab fleet pin line (in deploy/helm/values/providers/ailab.yaml or under deploy/components/, the PR's own
diff: its merge base against its head) whose source commit, the `# platform main @ sha-<40 hex>` provenance that
platform's scripts/ci/report-ailab-pin-drift.py reads, is not
  (a) `frozen_main` (platform main when the hold was activated) or an ancestor of it, or
  (b) in `allow`, an exception added by a reviewed ailab PR,
unless (c) the PR is `fleet_pin_pr`, the designated W8 fleet pin. A changed pin line without a full provenance
sha is refused. Runbook: docs/runbooks/owner-credentials.md § "The W8 fleet-pin hold".

A fleet pin line is an image digest (sha256:<64 hex>) outside a YAML comment that is a platform image: a
`.../strive/<name>@sha256:` reference, a `digest:` value in ailab.yaml, or any digest on a line that carries the
provenance marker. Third-party images (rclone, postgres, busybox, the hatchet chart) are not fleet pins. A pin
line whose exact text the merge base already has is unchanged, wherever it moved.

Protocol: `fleet_pin_hold.py DIR PR HEAD_SHA` reads only files in DIR, so every forge read stays in the gate's
own `get` (scripts/gitea-api.sh as workstation-bot, no owner credential). It prints either read requests, one
per line, after which the gate runs it again:
  GET <name> <api path>     save the body as DIR/<name>
  PAGES <name> <api path>   every page of a list, one JSON document per line, as DIR/<name>
(a failed read is left as DIR/<name>.failed holding its first line, e.g. `HTTP 404`), or one verdict line:
  OFF <text>       armed or released: no hold
  OK <text>        active, and nothing the PR changes is held
  REFUSE <text>    active and a changed pin is held, or the hold or a forge answer cannot be read as expected
  READFAIL <text>  a read the verdict needs failed
Tests: scripts/tests/test_fleet_pin_hold.py, and the gate's in scripts/tests/test_gitea_owner_merge.py.
"""
import json
import os
import re
import sys
from collections import Counter

HOLD_FILE = "scripts/owner-ops/w8-fleet-pin-hold.json"
HOLD_READ = f"/repos/cchifor/ailab/raw/{HOLD_FILE}?ref=main"
PLATFORM = "/repos/cchifor/platform"
VALUES = "deploy/helm/values/providers/ailab.yaml"
COMPONENTS = "deploy/components/"
STATES = ("armed", "active", "released")
SHA40 = re.compile(r"[0-9a-f]{40}")
API_PATH = re.compile(r"[A-Za-z0-9/_.,-]+")  # what scripts/gitea-api.sh accepts in a path
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
STRIVE_IMAGE = re.compile(r"/strive/[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}")
VALUES_DIGEST = re.compile(r"""\bdigest:\s*["']?sha256:[0-9a-f]{64}""")
# platform scripts/ci/report-ailab-pin-drift.py PROVENANCE_RE: the FIRST marker on the line is the provenance.
PROVENANCE = re.compile(r"platform\s+main\s+@\s+sha-([0-9a-f]{7,40})")
COMMENT = re.compile(r"(?:^|\s)#")
RULE = ("while the hold is active, a changed fleet pin must be built from frozen_main or an ancestor of it, be "
        "allow-listed, or be in the designated W8 fleet-pin PR")
HOW = (f"to proceed: pin an image built at or before the frozen point; or add the commit to `allow` (sha, reason, "
       f"approved) in {HOLD_FILE} through a reviewed ailab PR; or, for the W8 fleet pin itself, set fleet_pin_pr "
       f"to this PR the same way (docs/runbooks/owner-credentials.md)")


class ReadFailed(Exception):
    pass


def in_scope(path):
    return path == VALUES or path.startswith(COMPONENTS)


def is_pin(path, line):
    """True when LINE (of the file at PATH) pins a platform image."""
    m = COMMENT.search(line)
    code = line[:m.start()] if m else line
    if not DIGEST.search(code):
        return False
    return bool(STRIVE_IMAGE.search(code) or PROVENANCE.search(line)
                or (path == VALUES and VALUES_DIGEST.search(code)))


def changed_pins(path, base_text, head_text):
    """(line number, line) of each fleet pin line in HEAD_TEXT that BASE_TEXT does not have, compared as stripped
    text and counted (one more copy of an existing pin line is a change)."""
    have = Counter(line.strip() for line in base_text.splitlines())
    out = []
    for n, line in enumerate(head_text.splitlines(), start=1):
        if not is_pin(path, line):
            continue
        key = line.strip()
        if have[key] > 0:
            have[key] -= 1
        else:
            out.append((n, key))
    return out


def provenance(line):
    m = PROVENANCE.search(line)
    return m.group(1) if m else None


def parse_hold(text):
    """The hold as a dict; ValueError naming what is malformed. Only an active hold needs more than its state."""
    hold = json.loads(text)
    if not isinstance(hold, dict):
        raise ValueError("not a JSON object")
    state = hold.get("state")
    if state not in STATES:
        raise ValueError(f"state {state!r} is not one of {', '.join(STATES)}")
    if state != "active":
        return hold
    if not (isinstance(hold.get("frozen_main"), str) and SHA40.fullmatch(hold["frozen_main"])):
        raise ValueError("an active hold needs frozen_main, a 40-hex platform commit")
    pr = hold.get("fleet_pin_pr")
    if pr is not None and not (type(pr) is int and pr > 0):
        raise ValueError("fleet_pin_pr must be null or a platform PR number")
    allow = hold.get("allow", [])
    if not isinstance(allow, list):
        raise ValueError("allow must be a list")
    for a in allow:
        if not (isinstance(a, dict) and isinstance(a.get("sha"), str) and SHA40.fullmatch(a["sha"])
                and all(isinstance(a.get(k), str) and a[k].strip() for k in ("reason", "approved"))):
            raise ValueError(f"allow entry {a!r} needs a 40-hex sha, a reason and an approval")
    return hold


def evaluate(d, pr, head):
    """One pass over what D holds: the reads still needed, or a one-line verdict (see the module docstring)."""
    reqs = []

    def failed(name):
        p = os.path.join(d, name + ".failed")
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read().strip() or "read failed"

    def read(kind, name, path, fail_ok=False):
        err = failed(name)
        if err is not None:
            if fail_ok:
                return err, False
            raise ReadFailed(f"{kind} {path}: {err}")
        p = os.path.join(d, name)
        if not os.path.exists(p):
            line = f"{kind} {name} {path}"
            if line not in reqs:
                reqs.append(line)
            return None, True
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read(), True

    text, _ = read("GET", "hold.json", HOLD_READ)
    if text is None:
        return reqs
    try:
        hold = parse_hold(text)
    except ValueError as e:
        return [f"REFUSE {HOLD_FILE} on ailab main is malformed: {e}"]
    rec = hold.get("record") if isinstance(hold.get("record"), str) else HOLD_FILE
    if hold["state"] != "active":
        return [f"OFF {rec} is {hold['state']}: no hold on fleet pins ({HOLD_FILE} on ailab main)"]
    frozen = hold["frozen_main"]
    tag = f"{rec} is ACTIVE (frozen at platform main {frozen})"
    if hold.get("fleet_pin_pr") == pr:
        return [f"OK {tag}: #{pr} is the designated W8 fleet-pin PR (fleet_pin_pr)"]

    prj, _ = read("GET", "pr.json", f"{PLATFORM}/pulls/{pr}")
    pages, _ = read("PAGES", "files.jsonl", f"{PLATFORM}/pulls/{pr}/files")
    if reqs:
        return reqs
    prj = json.loads(prj)
    if (prj.get("head") or {}).get("sha") != head:
        return [f"REFUSE {tag}: the PR's head is no longer {head}"]
    base = prj.get("merge_base") or ""
    if not SHA40.fullmatch(base):
        return [f"REFUSE {tag}: the PR has no merge base, so its pin changes cannot be told"]
    files = [f for line in pages.splitlines() if line.strip() for f in json.loads(line)]
    want = prj.get("changed_files")
    if type(want) is not int or len(files) < want:
        return [f"REFUSE {tag}: the PR's file list is incomplete ({len(files)} listed, changed_files={want})"]
    # Gitea builds every entry's raw_url from the head the list was computed at: refuse a list of another head.
    stale = [f.get("filename") for f in files if f"/commit/{head}/" not in (f.get("raw_url") or "")]
    if stale:
        return [f"REFUSE {tag}: the PR's file list is not at {head} ({stale[0]}); run again"]

    texts = []
    for i, f in enumerate(files):
        name, status = f.get("filename") or "", f.get("status")
        if not in_scope(name) or status in ("deleted", "unchanged"):
            continue
        if status not in ("added", "copied", "changed", "renamed"):
            return [f"REFUSE {tag}: {name} has a file status the hold does not know: {status!r}"]
        src = {"changed": name, "renamed": f.get("previous_filename") or ""}.get(status, "")
        if not in_scope(src):
            src = ""  # added, copied, or moved in from outside the pin files: every pin line in it is new
        for p in filter(None, (name, src)):
            if not API_PATH.fullmatch(p) or ".." in p or "//" in p:
                return [f"REFUSE {tag}: cannot read {p!r} through scripts/gitea-api.sh (its path characters)"]
        head_text, _ = read("GET", f"head-{i}", f"{PLATFORM}/raw/{name}?ref={head}")
        base_text, _ = read("GET", f"base-{i}", f"{PLATFORM}/raw/{src}?ref={base}") if src else ("", True)
        texts.append((name, base_text, head_text))
    if reqs:
        return reqs

    changed = [(name, n, line) for name, b, h in texts for n, line in changed_pins(name, b, h)]
    if not changed:
        return [f"OK {tag}: the PR changes no fleet pin line"]
    allow = {a["sha"] for a in hold.get("allow") or []}
    held, passed = [], Counter()
    for name, n, line in changed:
        sha = provenance(line)
        where = f"{name}:{n}"
        if sha is None or not SHA40.fullmatch(sha):
            held.append(f"{where} has no `# platform main @ sha-<40 hex>` provenance"
                        + (f" (sha-{sha} is not a full sha)" if sha else ""))
        elif sha == frozen:
            passed["at the frozen point"] += 1
        elif sha in allow:
            passed["allow-listed"] += 1
        else:
            body, ok = read("GET", f"anc-{sha}",
                            f"{PLATFORM}/commits?sha={sha}&not={frozen}&limit=1&stat=false&verification=false"
                            "&files=false", fail_ok=True)
            if body is None:
                continue
            if not ok:
                if not body.startswith("HTTP 404"):
                    raise ReadFailed(f"the ancestry of sha-{sha}: {body}")
                held.append(f"{where} sha-{sha} is not a commit of cchifor/platform")
                continue
            # commits reachable from sha but not from frozen_main: none iff sha is frozen_main or its ancestor
            later = json.loads(body)
            if not isinstance(later, list):
                raise ValueError(f"the ancestry of sha-{sha} is not a commit list")
            if later:
                held.append(f"{where} sha-{sha} is not frozen_main or an ancestor of it (built after the frozen "
                            f"point)")
            else:
                passed["before the frozen point"] += 1
    if reqs:
        return reqs
    if held:
        return [f"REFUSE {tag}: {len(held)} of {len(changed)} changed fleet pin line(s) held: " + "; ".join(held)
                + f" | rule: {RULE} | {HOW}"]
    return [f"OK {tag}: {len(changed)} changed fleet pin line(s), none held ("
            + ", ".join(f"{v} {k}" for k, v in passed.items()) + ")"]


def step(d, pr, head):
    """evaluate(), with a failed read as READFAIL and an answer it cannot parse as REFUSE (fail closed)."""
    try:
        return evaluate(d, pr, head)
    except ReadFailed as e:
        return [f"READFAIL {e}"]
    except (ValueError, TypeError, AttributeError, KeyError) as e:
        return [f"REFUSE a forge answer the fleet-pin hold cannot read: {e}"]


def main(argv):
    if len(argv) != 4 or not re.fullmatch(r"[1-9][0-9]*", argv[2]) or not SHA40.fullmatch(argv[3]):
        print("usage: fleet_pin_hold.py DIR PR HEAD_SHA", file=sys.stderr)
        return 2
    print("\n".join(step(argv[1], int(argv[2]), argv[3])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
