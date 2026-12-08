#!/usr/bin/env python3
"""The W8 fleet-pin hold's detective sweep (ailab#2191): did any pin get past the owner merge gate?

While the hold record (scripts/owner-ops/w8-fleet-pin-hold.json on ailab main, read as the gate reads it) is
active, this judges every commit on platform main's first-parent history after SINCE (default: the record's
frozen_main). Each one must be the merge of a platform PR. GET /commits/<sha>/pull finds the PR, but proves only
an association: the PR is accepted only when it is merged with exactly this commit as its merge_commit_sha, and
anything else is UNMAPPED. That PR is judged by the gate's own rule, fleet_pin_hold.evaluate(), with fleet_pin_pr
and `allow` treated exactly as the gate treats them. What is judged is what the commit put on main: its first
parent against the commit, over the commit's OWN changed files (GET /git/commits/<sha>?files=true, which Gitea
computes against the first parent). (Platform merges branches that are behind main, so the PR head alone would
show main's newer lines as reversed changes.) A commit that changes any file its PR's file list does not name is
HELD (rule: commit changes files outside its PR), and fleet_pin_pr's exemption does not apply to it: Gitea's
"mark as manually merged" can attach a directly pushed commit to any PR.

Protocol, as for fleet_pin_hold.py: `fleet_pin_sweep.py DIR [--since SHA]` reads files in DIR (it also makes one
directory per PR and merge commit there, with a copy of the record) and prints either read requests, one per line
(`GET|PAGES|REG <name> <path>`; a failed read is left as DIR/<name>.failed with its first line), after which
scripts/fleet-pin-sweep.sh runs it again, or its report: one line per main commit, then `SUMMARY ...` and
`EXIT <code>`. A line is
  OK #<pr> <merge> <title>: ...        nothing the merge changed is held
  HELD #<pr> <merge> <title>: ...      a pin got past the gate: the gate's refusal, with file:line, sha and rule;
                                       or the commit changes files outside its PR
  READFAIL #<pr> | <merge>: ...        a read it needs failed
  UNMAPPED <merge>: ...                no PR merged as that main commit (a direct push?)
EXIT is 1 when any line is not OK, or the sweep itself cannot run (fail closed); 0 otherwise, and when the
record is not active. Tests: scripts/tests/test_fleet_pin_sweep.py.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_pin_hold as hold  # noqa: E402  (the gate's rule, next to this file)

PLATFORM = hold.PLATFORM
SHA40 = hold.SHA40
REQUESTS = ("GET ", "PAGES ", "REG ")
QUERY = "stat=false&verification=false&files=false"


def sweep(d, since=None):
    """One pass over what D holds: the reads still needed, or the report (see the module docstring)."""
    reqs = []

    def read(kind, name, path, fail_ok=False):
        """The body once read; None while requested; with FAIL_OK a failure is returned as ("failed", line)."""
        p = os.path.join(d, name)
        if os.path.exists(p + ".failed"):
            with open(p + ".failed", encoding="utf-8", errors="replace") as f:
                err = f.read().strip() or "read failed"
            if fail_ok:
                return ("failed", err)
            raise hold.ReadFailed(f"{kind} {path}: {err}")
        if not os.path.exists(p):
            line = f"{kind} {name} {path}"
            if line not in reqs:
                reqs.append(line)
            return None
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()

    text = read("GET", "hold.json", hold.HOLD_READ)
    if text is None:
        return reqs
    try:
        record = hold.parse_hold(text)
    except ValueError as e:
        return [f"ERROR {hold.HOLD_FILE} on ailab main is malformed: {e}", "EXIT 1"]
    rec = record.get("record") if isinstance(record.get("record"), str) else hold.HOLD_FILE
    if record["state"] != "active":
        return [f"OFF {rec} is {record['state']}: nothing to sweep", "EXIT 0"]
    since = since or record["frozen_main"]

    branch = read("GET", "main.json", f"{PLATFORM}/branches/main")
    if branch is None:
        return reqs
    main = (json.loads(branch).get("commit") or {}).get("id") or ""
    if not SHA40.fullmatch(main):
        return [f"ERROR cannot tell platform main's head from GET {PLATFORM}/branches/main", "EXIT 1"]
    # empty exactly when SINCE is main or an ancestor of it
    later = read("GET", "since.json", f"{PLATFORM}/commits?sha={since}&not={main}&limit=1&{QUERY}")
    pages = read("PAGES", "commits.jsonl", f"{PLATFORM}/commits?sha={main}&not={since}&{QUERY}")
    if reqs:
        return reqs
    if json.loads(later):
        return [f"ERROR {since} is not platform main or an ancestor of it (main is {main})", "EXIT 1"]
    parents = {c["sha"]: [p["sha"] for p in c.get("parents") or []]
               for line in pages.splitlines() if line.strip() for c in json.loads(line)}
    chain, c = [], main
    while c != since:  # main's first-parent history back to SINCE: one merge per PR
        if c not in parents or not parents[c] or len(chain) > len(parents):
            return [f"ERROR main's first-parent history does not reach {since}: give --since a commit of it", "EXIT 1"]
        chain.append(c)
        c = parents[c][0]
    chain.reverse()

    lines = []
    for m in chain:
        pull = read("GET", f"pull-{m}.json", f"{PLATFORM}/commits/{m}/pull", fail_ok=True)
        if pull is None:
            continue
        if isinstance(pull, tuple):
            if pull[1].startswith("HTTP 404"):
                lines.append(f"UNMAPPED {m}: no merged platform PR for this main commit (a direct push?); judge it "
                             "by hand")
            else:
                lines.append(f"READFAIL {m}: GET {PLATFORM}/commits/{m}/pull: {pull[1]}")
            continue
        pr = json.loads(pull)
        n, prhead = pr.get("number"), (pr.get("head") or {}).get("sha") or ""
        title = " ".join(str(pr.get("title") or "").split())[:100]
        if type(n) is not int or n < 1 or not SHA40.fullmatch(prhead):
            lines.append(f"READFAIL {m}: cannot read the PR of this merge")
            continue
        # The lookup proves an association only: this commit must BE that PR's merge.
        if pr.get("merged") is not True or pr.get("merge_commit_sha") != m:
            lines.append(f"UNMAPPED {m}: the commit's PR #{n} is " + (
                f"merged as {pr.get('merge_commit_sha')}" if pr.get("merged") is True else "not merged")
                + ", so this main commit is not its merge; judge it by hand")
            continue
        key = f"pr-{n}-{m}"  # one PR, one merge commit: two commits never share a base and a head
        # What the commit itself changed (Gitea: its first parent against it), and what its PR changed. A commit
        # that changes a file its PR does not (a direct push marked as the PR's manual merge) is held, and the PR's
        # fleet_pin_pr exemption does not cover it.
        own = read("GET", f"{key}-commit.json", f"{PLATFORM}/git/commits/{m}?stat=false&verification=false&files=true")
        prfiles = read("PAGES", f"{key}-files.jsonl", f"{PLATFORM}/pulls/{n}/files")
        if own is None or prfiles is None:
            continue
        own = json.loads(own).get("files")
        listed = [f for line in prfiles.splitlines() if line.strip() for f in json.loads(line)]
        if not isinstance(own, list) or type(pr.get("changed_files")) is not int or len(listed) < pr["changed_files"]:
            lines.append(f"READFAIL #{n} {m[:12]} {title}: cannot read the commit's own files or the PR's complete "
                         "file list")
            continue
        status = {"added": "added", "removed": "deleted", "modified": "changed"}
        files = [{"filename": f.get("filename"), "status": status.get(f.get("status"), f.get("status"))} for f in own]
        in_pr = {p for f in listed for p in (f.get("filename"), f.get("previous_filename")) if p}
        outside = sorted({f["filename"] for f in files} - in_pr)
        sub = os.path.join(d, key)
        if not os.path.isdir(sub):
            os.makedirs(sub)
            with open(os.path.join(sub, "hold.json"), "w", encoding="utf-8", newline="\n") as f:
                f.write(text)  # the record this sweep read, for the gate's rule
        out = hold.step(sub, n, prhead, base_ref=parents[m][0], head_ref=m, files=files, designate=not outside)
        if out[0].startswith(REQUESTS):
            reqs.extend(f"{kind} {key}/{rest}" for kind, rest in (line.split(" ", 1) for line in out))
            continue
        word, _, verdict = out[0].partition(" ")
        label = {"OK": "OK", "REFUSE": "HELD", "READFAIL": "READFAIL"}.get(word, "HELD")
        if outside:
            shown = ", ".join(outside[:5]) + (f" and {len(outside) - 5} more" if len(outside) > 5 else "")
            label, verdict = "HELD", (f"rule: commit changes files outside its PR ({shown}), so it is not that PR's "
                                      f"merge alone and fleet_pin_pr does not cover it | {verdict}")
        lines.append(f"{label} #{n} {m[:12]} {title}: {verdict}")
    if reqs:
        return reqs
    bad = sum(1 for line in lines if not line.startswith("OK "))
    return ([f"SWEEP {rec} is ACTIVE: {len(chain)} commit(s) on platform main after {since}, up to {main}"]
            + lines + [f"SUMMARY {len(lines) - bad} OK, {bad} not OK", f"EXIT {1 if bad else 0}"])


def step(d, since=None):
    """sweep(), failing closed: a failed read or an answer it cannot parse ends with EXIT 1."""
    try:
        return sweep(d, since)
    except hold.ReadFailed as e:
        return [f"READFAIL {e}", "EXIT 1"]
    except (ValueError, TypeError, AttributeError, KeyError) as e:
        return [f"ERROR a forge answer the sweep cannot read: {e}", "EXIT 1"]


def main(argv):
    args = argv[1:]
    since = None
    if len(args) == 3 and args[1] == "--since" and SHA40.fullmatch(args[2]):
        since = args[2]
    elif len(args) != 1:
        print("usage: fleet_pin_sweep.py DIR [--since <40-hex platform commit>]", file=sys.stderr)
        return 2
    if hasattr(sys.stdout, "reconfigure"):  # a pipe on Windows defaults to the ANSI code page; PR titles are UTF-8
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print("\n".join(step(args[0], since)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
