#!/usr/bin/env python3
"""The W8 fleet-pin hold (platform PCO-07 / W8-A3, record ailab#2191), applied by scripts/gitea-owner-merge.sh.

The state is scripts/owner-ops/w8-fleet-pin-hold.json as it is on ailab `main`, never a local checkout's copy.
"armed" and "released" change nothing. While it is "active", a cchifor/platform PR is refused when its own diff
(merge base against head) of deploy/helm/values/providers/ailab.yaml or of any file under deploy/components/
  1. changes or adds a fleet pin line whose source commit, the `# platform main @ sha-<40 hex>` provenance that
     platform's scripts/ci/report-ailab-pin-drift.py reads, is missing, or is not
       (a) `frozen_main` (platform main when the hold was activated) or an ancestor of it, or
       (b) in `allow`, an exception added by a reviewed ailab PR,
     where `fleet_pin_pr`, the designated W8 fleet pin, is exempt from (a) and (b) only: its provenance is still
     required, and 2 and 3 still apply to it. When `fleet_pin_head` (a 40-hex commit) is set too, the exemption
     holds at that head of the PR only: any other head of it is judged like any other PR, so a later push to the
     designated PR is not exempt by its number alone. A `released` hold may record its `release` (at, by, reason,
     for_pr, for_head): every PR is then OFF except `for_pr` at any head but `for_head`, which is refused;
  2. changes or adds a fleet pin line whose digest is not the image built from that commit: on registry.chifor.me
     (read anonymously), the linux/amd64 image's OCI config label `org.opencontainers.image.revision` must equal
     the provenance sha. Every answer is checked against the digest that names it (index, manifest, config);
     a mismatch, a missing label or a registry that does not answer refuses;
  3. changes or adds a platform image reference that is not a digest: a `<host>/strive/...` reference without
     `@sha256:`, or in ailab.yaml an `image:` value other than `{ digest: "sha256:..." }` or an image block's
     `tag`, `repository`, `registry` or non-digest `digest`; or removes digest pins of a repository without
     adding as many (a digest turned into a tag, a placeholder, or a deleted line).
Runbook: docs/runbooks/owner-credentials.md § "The W8 fleet-pin hold".

A fleet pin line is an image digest (sha256:<64 hex>) outside a YAML comment that is a platform image: a
`strive/<name>[:tag]@sha256:` reference (after any registry host, or none), a `digest:` value in ailab.yaml, or any
digest on a line that carries the provenance marker. A platform reference is `strive/<name>` after a registry host
(a dotted name or IP, localhost, or a name with a port; any case) or after no host at all (Docker Hub's, which is
not ours, so it never verifies). Third-party images (rclone, postgres, busybox, the hatchet chart) are not fleet
pins. A tag next to a digest does not matter: the digest is what runs, so it is held like any other. A line
whose text the merge base already has is unchanged, wherever it moved. A values digest's image is its image
block's `registry`/`repository` when set, else registry.chifor.me/strive/<top-level key> (keycloakSync is
keycloak-realm-sync, as in platform's pin_bump.py).

Protocol: `fleet_pin_hold.py DIR PR HEAD_SHA` reads only files in DIR, so every read stays in the gate's own
helpers (the forge through scripts/gitea-api.sh as workstation-bot, the registry anonymously; no owner
credential). It prints either read requests, one per line, after which the gate runs it again:
  GET <name> <api path>        save the body as DIR/<name>
  PAGES <name> <api path>      every page of a list, one JSON document per line, as DIR/<name>
  REG <name> <registry path>   GET https://registry.chifor.me<path> with no credential, the body byte for byte
(a failed read is left as DIR/<name>.failed holding its first line, e.g. `HTTP 404`), or one verdict line:
  OFF <text>       armed or released: no hold
  OK <text>        active, and nothing the PR changes is held
  REFUSE <text>    active and something the PR changes is held, or the hold or a forge answer is not as expected
  READFAIL <text>  a forge read the verdict needs failed
Tests: scripts/tests/test_fleet_pin_hold.py, and the gate's in scripts/tests/test_gitea_owner_merge.py.
"""
import hashlib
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
REGISTRY_HOST = "registry.chifor.me"
REVISION = "org.opencontainers.image.revision"
VALUES_KEY_REPOSITORIES = {"keycloakSync": "keycloak-realm-sync"}  # platform scripts/ci/pin_bump.py
STATES = ("armed", "active", "released")
SHA40 = re.compile(r"[0-9a-f]{40}")
API_PATH = re.compile(r"[A-Za-z0-9/_.,-]+")  # what scripts/gitea-api.sh accepts in a path
REPOSITORY = re.compile(r"[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# `digest: sha256:...`, the key bare or quoted (a JSON-style flow mapping is YAML too)
VALUES_DIGEST = re.compile(r"""\bdigest["']?\s*:\s*["']?sha256:[0-9a-f]{64}""")
DIGEST_VALUE = re.compile(r"""(?:"sha256:[0-9a-f]{64}"|'sha256:[0-9a-f]{64}'|sha256:[0-9a-f]{64})""")
INLINE_DIGEST = re.compile(r"""\{\s*["']?digest["']?\s*:\s*""" + DIGEST_VALUE.pattern + r"\s*\}")
# A platform image reference: strive/<name>[:tag][@sha256:<64 hex>] after a registry host (a dotted name or an IP,
# localhost, or a name with a port; any case), or after no host at all, where it starts a value (not a path
# segment such as /etc/strive/...).
PLATFORM_REF = re.compile(
    r"(?:(?P<host>(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+|localhost|[A-Za-z0-9-]+(?=:[0-9]+/))(?::[0-9]+)?)/"
    r"|(?<![A-Za-z0-9_./@:-]))"
    r"(?P<path>strive/[a-z0-9][^\s\"'\\@,{}\[\]]*)"
    r"(?:@(?P<digest>sha256:[0-9a-f]{64})(?![0-9a-f]))?")
KEY = re.compile(r"""\s*(?:-\s+)?["']?([A-Za-z0-9_.-]+)["']?\s*:(?:\s+(.*))?$""")
TOP_KEY = re.compile(r"([A-Za-z][A-Za-z0-9_-]*):")
# platform scripts/ci/report-ailab-pin-drift.py PROVENANCE_RE: the FIRST marker on the line is the provenance.
PROVENANCE = re.compile(r"platform\s+main\s+@\s+sha-([0-9a-f]{7,40})")
RULE = ("while the hold is active, a changed fleet pin must be a digest whose image's revision label equals its "
        "provenance sha, and that commit must be frozen_main or an ancestor of it or be allow-listed (the "
        "designated W8 fleet-pin PR is exempt from this last part only)")
HOW = (f"to proceed: pin, by digest, an image built at or before the frozen point; or add the commit to `allow` "
       f"(sha, reason, approved) in {HOLD_FILE} through a reviewed ailab PR; or, for the W8 fleet pin itself, set "
       f"fleet_pin_pr to this PR the same way (docs/runbooks/owner-credentials.md)")


class ReadFailed(Exception):
    pass


class _Pending(Exception):
    pass


class _Bad(Exception):
    pass


def in_scope(path):
    return path == VALUES or path.startswith(COMPONENTS)


def code_part(line):
    """LINE without its YAML comment: a `#` at the start or after whitespace, outside a quoted scalar (a quote
    opens one only where a scalar can start, so the apostrophe in `don't` does not)."""
    quote, skip = None, False
    for i, c in enumerate(line):
        if skip:
            skip = False
        elif quote:
            if (c == "\\" and quote == '"') or (c == "'" == quote and line[i + 1:i + 2] == "'"):
                skip = True  # an escape: \x in double quotes, '' in single quotes
            elif c == quote:
                quote = None
        elif c in "\"'" and (i == 0 or line[i - 1] in " \t:[{,-"):
            quote = c
        elif c == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def is_pin(path, line):
    """True when LINE (of the file at PATH) pins a platform image."""
    code = code_part(line)
    if not DIGEST.search(code):
        return False
    return bool(any(m["digest"] for m in PLATFORM_REF.finditer(code)) or PROVENANCE.search(line)
                or (path == VALUES and VALUES_DIGEST.search(code)))


def provenance(line):
    m = PROVENANCE.search(line)
    return m.group(1) if m else None


def diff_lines(base_lines, head_lines):
    """(head indices whose stripped text the base lacks, base indices whose stripped text the head lacks), counted
    (one more copy of an existing line is a change)."""
    def extra(a, b):
        have = Counter(line.strip() for line in b)
        out = []
        for i, line in enumerate(a):
            k = line.strip()
            if have[k] > 0:
                have[k] -= 1
            else:
                out.append(i)
        return out
    return extra(head_lines, base_lines), extra(base_lines, head_lines)


def changed_pins(path, base_text, head_text):
    """(line number, stripped line) of each fleet pin line in HEAD_TEXT that BASE_TEXT does not have."""
    head = head_text.splitlines()
    return [(i + 1, head[i].strip()) for i in diff_lines(base_text.splitlines(), head)[0] if is_pin(path, head[i])]


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _quiet(line):
    s = line.strip()
    return not s or s.startswith("#")


def _key(line):
    m = KEY.match(code_part(line).rstrip())
    return (m.group(1), (m.group(2) or "").strip()) if m else (None, "")


def _parent(lines, i):
    """The index of the line that opens LINES[i]'s mapping (the nearest earlier line indented less), or None."""
    k = _indent(lines[i])
    for j in range(i - 1, -1, -1):
        if not _quiet(lines[j]) and _indent(lines[j]) < k:
            return j
    return None


def values_image(lines, i):
    """(host, repository) of the ailab.yaml digest on LINES[i], or None when no top-level key encloses it."""
    host, repo = REGISTRY_HOST, None
    p = _parent(lines, i)
    if p is not None and _key(lines[p])[0] == "image" and _key(lines[i])[0] == "digest":  # an `image:` block
        for j in range(p + 1, len(lines)):
            if _quiet(lines[j]):
                continue
            if _indent(lines[j]) <= _indent(lines[p]):
                break
            key, value = _key(lines[j])
            if key == "repository":
                repo = value.strip("\"'")
            elif key == "registry":
                host = value.strip("\"'").lower()
    if repo is not None and "/" in repo and "." in repo.split("/", 1)[0]:
        host, repo = repo.split("/", 1)
    if repo is None:
        top = next((m.group(1) for line in reversed(lines[:i]) for m in [TOP_KEY.match(line)] if m), None)
        if top is None:
            return None
        repo = "strive/" + VALUES_KEY_REPOSITORIES.get(top, top)
    return host, repo


def pin_refs(path, lines, i):
    """[(host, repository, digest)] that the pin line LINES[i] pins, or None when its image cannot be told."""
    code = code_part(lines[i])
    refs = [((m["host"] or "docker.io").lower(), m["path"].split(":")[0], m["digest"])
            for m in PLATFORM_REF.finditer(code) if m["digest"]]
    if refs:
        return refs
    m = VALUES_DIGEST.search(code) if path == VALUES else None
    img = values_image(lines, i) if m else None
    return [(img[0], img[1], DIGEST.search(m.group(0)).group(0))] if img else None


def non_digest_ref(path, lines, i):
    """Why LINES[i] is a platform image reference that is not a digest, or None."""
    code = code_part(lines[i])
    for m in PLATFORM_REF.finditer(code):
        if not m["digest"]:
            return f"names the platform image {m.group(0)} without a digest"
    if path != VALUES:
        return None
    key, value = _key(lines[i])
    ref = PLATFORM_REF.fullmatch(re.sub(r"^&\S+\s+", "", value).strip("\"'"))
    if key == "image" and value and not INLINE_DIGEST.fullmatch(value) and not (ref and ref["digest"]):
        return f"sets an image to {value}, not to a digest"
    if key in ("tag", "repository", "registry", "digest") and not (key == "digest" and DIGEST_VALUE.fullmatch(value)):
        p = _parent(lines, i)
        if p is not None and _key(lines[p])[0] == "image":
            return f"sets an image's {key} to {value or 'nothing'}, not a digest"
    return None


def parse_hold(text):
    """The hold as a dict; ValueError naming what is malformed. Only an active hold needs more than its state."""
    hold = json.loads(text)
    if not isinstance(hold, dict):
        raise ValueError("not a JSON object")
    state = hold.get("state")
    if state not in STATES:
        raise ValueError(f"state {state!r} is not one of {', '.join(STATES)}")
    rel = hold.get("release")
    if rel is not None:
        if state != "released":
            raise ValueError("release is recorded only on a released hold")
        if not (isinstance(rel, dict) and type(rel.get("for_pr")) is int and rel["for_pr"] > 0
                and isinstance(rel.get("for_head"), str) and SHA40.fullmatch(rel["for_head"])
                and all(isinstance(rel.get(k), str) and rel[k].strip() for k in ("at", "by", "reason"))):
            raise ValueError("release needs at, by and reason, a for_pr PR number and a 40-hex for_head")
    if state != "active":
        return hold
    if not (isinstance(hold.get("frozen_main"), str) and SHA40.fullmatch(hold["frozen_main"])):
        raise ValueError("an active hold needs frozen_main, a 40-hex platform commit")
    pr = hold.get("fleet_pin_pr")
    if pr is not None and not (type(pr) is int and pr > 0):
        raise ValueError("fleet_pin_pr must be null or a platform PR number")
    pin_head = hold.get("fleet_pin_head")
    if pin_head is not None and not (isinstance(pin_head, str) and SHA40.fullmatch(pin_head) and pr is not None):
        raise ValueError("fleet_pin_head must be null, or a 40-hex commit together with fleet_pin_pr")
    allow = hold.get("allow", [])
    if not isinstance(allow, list):
        raise ValueError("allow must be a list")
    for a in allow:
        if not (isinstance(a, dict) and isinstance(a.get("sha"), str) and SHA40.fullmatch(a["sha"])
                and all(isinstance(a.get(k), str) and a[k].strip() for k in ("reason", "approved"))):
            raise ValueError(f"allow entry {a!r} needs a 40-hex sha, a reason and an approval")
    return hold


def evaluate(d, pr, head, base_ref=None, head_ref=None, files=None, designate=True):
    """One pass over what D holds: the reads still needed, or a one-line verdict (see the module docstring).

    The gate diffs the PR's merge base against its HEAD, over the PR's file list. The sweep (fleet_pin_sweep.py)
    judges what a main commit did instead: BASE_REF (its first parent) against HEAD_REF (the commit), over FILES,
    the commit's own changed files ([{filename, status}] in the PR-files vocabulary), with no PR read at all; and
    with DESIGNATE false, fleet_pin_pr's exemption does not apply."""
    reqs = []

    def read(kind, name, path, fail_ok=False, binary=False):
        """(body, True) once read, (None, True) while requested, (error, False) when it failed and FAIL_OK."""
        p = os.path.join(d, name)
        if os.path.exists(p + ".failed"):
            with open(p + ".failed", encoding="utf-8", errors="replace") as f:
                err = f.read().strip() or "read failed"
            if fail_ok:
                return err, False
            raise ReadFailed(f"{kind} {path}: {err}")
        if not os.path.exists(p):
            line = f"{kind} {name} {path}"
            if line not in reqs:
                reqs.append(line)
            return None, True
        with open(p, "rb") as f:
            data = f.read()
        return (data if binary else data.decode("utf-8", "replace")), True

    def revision(repo, digest):
        """("pending" | "bad" | "ok", detail): the revision label of the linux/amd64 image REPO@DIGEST names."""
        def fetch(kind, dg):
            body, ok = read("REG", f"reg-{repo.replace('/', '_')}-{kind}-{dg[7:]}", f"/v2/{repo}/{kind}/{dg}",
                            fail_ok=True, binary=True)
            if body is None:
                raise _Pending()
            if not ok:
                raise _Bad(f"{REGISTRY_HOST} did not serve {repo} {kind}/{dg} ({body})")
            if "sha256:" + hashlib.sha256(body).hexdigest() != dg:
                raise _Bad(f"{REGISTRY_HOST}'s answer for {repo} {kind}/{dg} does not match that digest")
            doc = json.loads(body)
            if not isinstance(doc, dict):
                raise _Bad(f"{REGISTRY_HOST}'s answer for {repo} {kind}/{dg} is not a JSON object")
            return doc

        try:
            doc = fetch("manifests", digest)
            if isinstance(doc.get("manifests"), list):  # an index: the linux/amd64 image is what ailab runs
                kids = [c.get("digest") for c in doc["manifests"] if isinstance(c, dict)
                        and (c.get("platform") or {}).get("os") == "linux"
                        and (c.get("platform") or {}).get("architecture") == "amd64"]
                if len(kids) != 1 or not DIGEST.fullmatch(kids[0] or ""):
                    raise _Bad(f"the index {repo}@{digest} has no single linux/amd64 image")
                doc = fetch("manifests", kids[0])
            cfg = (doc.get("config") or {}).get("digest") or ""
            if not DIGEST.fullmatch(cfg):
                raise _Bad(f"the manifest of {repo}@{digest} names no config")
            labels = (fetch("blobs", cfg).get("config") or {}).get("Labels") or {}
            return "ok", labels.get(REVISION)
        except _Pending:
            return "pending", None
        except _Bad as e:
            return "bad", str(e)
        except (ValueError, AttributeError, TypeError) as e:
            return "bad", f"an unreadable registry answer for {repo}@{digest}: {e}"

    text, _ = read("GET", "hold.json", HOLD_READ)
    if text is None:
        return reqs
    try:
        hold = parse_hold(text)
    except ValueError as e:
        return [f"REFUSE {HOLD_FILE} on ailab main is malformed: {e}"]
    rec = hold.get("record") if isinstance(hold.get("record"), str) else HOLD_FILE
    if hold["state"] != "active":
        rel = hold.get("release")
        if rel and designate and rel["for_pr"] == pr and rel["for_head"] != head:
            # A release granted for one PR at one head does not cover a later push to that PR.
            return [f"REFUSE {rec} was released for #{pr} at {rel['for_head']} only, not at {head} "
                    f"(release, {HOLD_FILE} on ailab main): a new head needs a reviewed change to the record"]
        return [f"OFF {rec} is {hold['state']}: no hold on fleet pins ({HOLD_FILE} on ailab main)"]
    frozen = hold["frozen_main"]
    # exempt from the frozen point and the allow list, nothing else
    # and, when fleet_pin_head is set, only at that head of the PR (a later push is not exempt by number alone)
    pin_head = hold.get("fleet_pin_head")
    numbered = designate and hold.get("fleet_pin_pr") == pr
    designated = numbered and pin_head in (None, head)
    tag = f"{rec} is ACTIVE (frozen at platform main {frozen})" + (
        f"; #{pr} is the designated W8 fleet-pin PR (fleet_pin_pr)" if designated else
        f"; #{pr} is the W8 fleet-pin PR only at {pin_head}, not at {head} (fleet_pin_head)" if numbered else "")

    if files is not None:  # the sweep: a commit's own files, first parent against the commit
        base = base_ref or ""
        if not SHA40.fullmatch(base) or not SHA40.fullmatch(head_ref or ""):
            return [f"REFUSE {tag}: no first parent and commit to diff"]
    else:
        prj, _ = read("GET", "pr.json", f"{PLATFORM}/pulls/{pr}")
        pages, _ = read("PAGES", "files.jsonl", f"{PLATFORM}/pulls/{pr}/files")
        if reqs:
            return reqs
        prj = json.loads(prj)
        if (prj.get("head") or {}).get("sha") != head:
            return [f"REFUSE {tag}: the PR's head is no longer {head}"]
        base = base_ref or prj.get("merge_base") or ""
        if not SHA40.fullmatch(base) or not SHA40.fullmatch(head_ref or head):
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
            src = ""  # added, copied, or moved in from outside the pin files: every line in it is new
        for p in filter(None, (name, src)):
            if not API_PATH.fullmatch(p) or ".." in p or "//" in p:
                return [f"REFUSE {tag}: cannot read {p!r} through scripts/gitea-api.sh (its path characters)"]
        head_text, _ = read("GET", f"head-{i}", f"{PLATFORM}/raw/{name}?ref={head_ref or head}")
        base_text, _ = read("GET", f"base-{i}", f"{PLATFORM}/raw/{src}?ref={base}") if src else ("", True)
        texts.append((name, src, base_text, head_text))
    if reqs:
        return reqs

    held, pins, added, removed = [], [], Counter(), []
    for name, src, base_text, head_text in texts:
        bl, hl = base_text.splitlines(), head_text.splitlines()
        new, gone = diff_lines(bl, hl)
        for i in new:
            why = non_digest_ref(name, hl, i)
            if why:
                held.append(f"{name}:{i + 1} {why}")
            elif is_pin(name, hl[i]):
                refs = pin_refs(name, hl, i)
                pins.append((f"{name}:{i + 1}", hl[i], refs))
                added.update(r[1] for r in refs or ())
        for i in gone:
            if is_pin(src, bl[i]):
                removed.extend((f"{src}:{i + 1}", r[1]) for r in pin_refs(src, bl, i) or ())
    for repo, n in Counter(r for _, r in removed).items():
        if added[repo] < n:
            where = ", ".join(w for w, r in removed if r == repo)
            held.append(f"{n - added[repo]} digest pin(s) of {repo} removed with no digest pin to replace them "
                        f"(merge base {where})")
    if not pins and not held:
        return [f"OK {tag}: the PR changes no fleet pin line"]

    allow = {a["sha"] for a in hold.get("allow") or []}
    passed = Counter()
    for where, line, refs in pins:
        sha = provenance(line)
        if sha is None or not SHA40.fullmatch(sha):
            held.append(f"{where} has no `# platform main @ sha-<40 hex>` provenance"
                        + (f" (sha-{sha} is not a full sha)" if sha else ""))
            continue
        problems, pending = [], False
        # 2. the digest is the image built from sha
        for host, repo, digest in refs or [(None, None, None)]:
            if repo is None:
                problems.append("cannot tell which registry.chifor.me image the digest is")
            elif host != REGISTRY_HOST or not REPOSITORY.fullmatch(repo) or ".." in repo:
                problems.append(f"{host}/{repo} is not an image the hold can verify on {REGISTRY_HOST}")
            else:
                state, rev = revision(repo, digest)
                if state == "pending":
                    pending = True
                elif state == "bad":
                    problems.append(rev)
                elif rev != sha:
                    problems.append(f"{repo}@{digest} has {REVISION}="
                                    + (rev if isinstance(rev, str) else "<missing>") + f", not the provenance sha-{sha}")
        # 1. the commit is frozen_main or an ancestor of it, or allow-listed (not asked of the W8 fleet pin)
        if designated:
            kind = "in the W8 fleet pin"
        elif sha == frozen:
            kind = "at the frozen point"
        elif sha in allow:
            kind = "allow-listed"
        else:
            kind = "before the frozen point"
            body, ok = read("GET", f"anc-{sha}",
                            f"{PLATFORM}/commits?sha={sha}&not={frozen}&limit=1&stat=false&verification=false"
                            "&files=false", fail_ok=True)
            if body is None:
                pending = True
            elif not ok:
                if not body.startswith("HTTP 404"):
                    raise ReadFailed(f"the ancestry of sha-{sha}: {body}")
                problems.append(f"sha-{sha} is not a commit of cchifor/platform")
            else:
                # commits reachable from sha but not from frozen_main: none iff sha is frozen_main or its ancestor
                later = json.loads(body)
                if not isinstance(later, list):
                    raise ValueError(f"the ancestry of sha-{sha} is not a commit list")
                if later:
                    problems.append(f"sha-{sha} is not frozen_main or an ancestor of it (built after the frozen "
                                    f"point)")
        if pending:
            continue
        if problems:
            held.append(f"{where} " + "; ".join(problems))
        else:
            passed[kind] += 1
    if reqs:
        return reqs
    if held:
        return [f"REFUSE {tag}: {len(held)} held: " + "; ".join(held) + f" | rule: {RULE} | {HOW}"]
    return [f"OK {tag}: {len(pins)} changed fleet pin line(s), none held ("
            + ", ".join(f"{v} {k}" for k, v in passed.items()) + f"; every digest's {REVISION} is its provenance)"]


def step(d, pr, head, base_ref=None, head_ref=None, files=None, designate=True):
    """evaluate(), with a failed forge read as READFAIL and an answer it cannot parse as REFUSE (fail closed)."""
    try:
        return evaluate(d, pr, head, base_ref, head_ref, files, designate)
    except ReadFailed as e:
        return [f"READFAIL {e}"]
    except (ValueError, TypeError, AttributeError, KeyError) as e:
        return [f"REFUSE a forge answer the fleet-pin hold cannot read: {e}"]


def main(argv):
    if len(argv) != 4 or not re.fullmatch(r"[1-9][0-9]*", argv[2]) or not SHA40.fullmatch(argv[3]):
        print("usage: fleet_pin_hold.py DIR PR HEAD_SHA", file=sys.stderr)
        return 2
    if hasattr(sys.stdout, "reconfigure"):  # a pipe on Windows defaults to the ANSI code page; forge text is UTF-8
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print("\n".join(step(argv[1], int(argv[2]), argv[3])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
