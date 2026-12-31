"""Read-only Gitea freeze ledger. Eligibility is a screening result, never merge authority."""
import argparse
import datetime
import hashlib
import html
import json
import os
import re
import urllib.parse
from pathlib import Path

from window_api import request

API = "https://git.chifor.me/api/v1"
REPOS = ["cchifor/ailab", "cchifor/platform", "cchifor/dsh-team-conductor", "cchifor/forge", "cchifor/relay",
         "cchifor/llm-router", "cchifor/dsh-acp-plus", "cchifor/workbricks", "cchifor/workbricks-apps",
         "cchifor/specpulse", "cchifor/repository-template", "cchifor/home", "cchifor/tracerig"]
BOTS = {"reviewer-claude": 47, "reviewer-codex": 48}
MARKER = re.compile(r"<!-- review-bot:v1 persona=(\S+) head=([0-9a-f]{40})(?: verdict=(\S+))? -->")
COVERAGE = re.compile(r"<!-- review-bot:v1\.cov persona=(\S+) head=([0-9a-f]{40}) base=(\S+) "
                      r"coverage=(\S+)(?: digest=([0-9a-f]{64}))? -->")


def get(path, **query):
    url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
    return request(url, "GITEA_TOKEN", scheme="token")


def pages(path, limit, **query):
    # Drafts occupy raw slots, even a whole page. Walk every raw offset.
    result = []
    reviews = path.endswith("/reviews")
    for page in range(1, 2001):
        batch, headers = get(path, page=page, limit=limit, **query)
        count = headers.get("x-total-count")
        count = int(count) if count is not None else None
        if page == 1:
            total = count
        if not isinstance(batch, list) or len(batch) > limit or count != total or (reviews and total is None):
            raise ValueError(f"incomplete pagination at {path}")
        result.extend(batch)
        if total is None:
            if len(batch) == limit:
                continue
            total = len(result)
        elif page * limit < total:
            continue
        if len(result) > total or (not reviews and len(result) != total):
            raise ValueError(f"count mismatch at {path}")
        field = "filename" if path.endswith("/files") else "id"
        if len({r[field] for r in result}) != len(result):
            raise ValueError(f"overlapping pages at {path}")
        return result, total
    raise ValueError(f"excessive pagination at {path}")


# Gitea's combined status is paged like a list: `total_count` and `state` describe the page
# (an empty trailing page reports `pending`), while `x-total-count` carries the real total.
# Checked on git.chifor.me 2026-12-20: 89 contexts as 50 + 39, total_count 50/39, header 89.
_STATES = ("error", "failure", "pending", "warning", "skipped", "success")


def engine_ci_state(page_states, contexts):
    """The aggregate the merge engine computes, so the audit predicts the engine and not the forge.

    Mirrors reviewer 0.3.0 `forge/ci.py` `combined_status(gitea=True)` (measured on Gitea 1.26.1):
    every page's own `state` joins the row states; `skipped` counts as `success`; any `failure`,
    `error` or `warning` is a failure; zero contexts must report exactly one `pending` page; and
    otherwise only all-`success` evidence is `success`. A missing or contradictory page state can
    therefore lower the result but never raise it to `success`.
    """
    states = list(page_states) + ["success" if s == "skipped" else s for s in contexts.values()]
    if any(s in ("failure", "error", "warning") for s in states):
        return "failure"
    if not contexts:
        if list(page_states) != ["pending"]:
            raise ValueError("inconsistent empty combined status")
        return "pending"
    return "success" if all(s == "success" for s in states) else "pending"


def combined_status(path, limit):
    contexts, total, page_states = {}, None, []
    for page in range(1, 2001):
        body, headers = get(path, page=page, limit=limit)
        header = headers.get("x-total-count")
        if header is None or not str(header).isdigit():
            raise ValueError(f"missing or inconsistent combined status at {path}")
        if page == 1:
            total = int(header)
        batch = body.get("statuses")
        if batch is None:
            batch = []
        if (int(header) != total or not isinstance(batch, list) or body.get("total_count") != len(batch)
                or len(batch) != min(limit, total - len(contexts))):
            raise ValueError(f"incomplete status pagination at {path}")
        page_states.append(body.get("state"))
        for item in batch:
            context = item.get("context")
            value = item.get("status", item.get("state"))
            if (not isinstance(context, str) or not context or context in contexts
                    or value not in _STATES):
                raise ValueError(f"invalid or duplicate CI context at {path}")
            contexts[context] = value
        if len(contexts) == total:
            try:
                return engine_ci_state(page_states, contexts), dict(sorted(contexts.items()))
            except ValueError:
                raise ValueError(f"inconsistent empty combined status at {path}") from None
    raise ValueError(f"excessive status pagination at {path}")


def review(raw):
    state = raw["state"]
    if state == "REQUEST_REVIEW" and raw.get("team") and not raw["user"]:
        return dict(id=raw["id"], login=None, uid=None, bot=False, state=state,
                    dismissed=False, submitted=None)
    login, uid = raw["user"]["login"].lower(), raw["user"]["id"]
    bot = login in BOTS and BOTS[login] == uid
    row = dict(id=raw["id"], login=login, uid=uid, bot=bot, state=state,
               official=raw.get("official"), dismissed=raw["dismissed"], stale=raw["stale"],
               commit=raw.get("commit_id"), submitted=raw.get("submitted_at"))
    if not bot or state in ("PENDING", "REQUEST_REVIEW"):
        return row
    body = raw.get("body") or ""
    row["chunks"] = "<!-- review-bot:chunks:v1 " in body
    kind = login.split("-")[1]
    ids = {kind, "r-" + hashlib.sha256(kind.encode()).hexdigest()[:8]}
    matches = MARKER.findall(body)
    if matches and matches[-1][0] in ids:
        persona, head, verdict = matches[-1]
        row.update(persona=persona, marker_head=head, verdict=verdict or "findings")
        if "review-bot:v1.cov" in body:
            cov = COVERAGE.findall(body)
            if len(cov) == 1 and cov[0][0] in ids and cov[0][1] == head:
                row.update(base=cov[0][2], coverage=cov[0][3], digest=cov[0][4])
            else:
                row["coverage"] = "invalid"
    return row


def grants(policy, name, repo):
    return set(policy[name]) | set(policy[name + "_by_repo"].get(repo, []))


def ledger(repo, pr, limit, policy):
    number, head, base = pr["number"], pr["head"]["sha"], pr["base"]["ref"]
    root = f"/repos/{repo}/pulls/{number}"
    files, _ = pages(root + "/files", limit)
    paths = sorted({f[k] for f in files for k in ("filename", "previous_filename") if f.get(k)})
    ci, contexts = combined_status(f"/repos/{repo}/commits/{head}/status", limit)
    raw, total = pages(root + "/reviews", limit)
    reviews = sorted(map(review, raw), key=lambda r: (r["submitted"] or "", r["id"]))
    author = pr["user"]["login"].lower()
    labels = sorted(label["name"] for label in pr["labels"] or [])
    guarded = [p for p in paths if p.startswith(tuple(policy["guarded_paths"]))]
    rules = grants(policy, "owner_approval_paths", repo)
    owner_paths = [p for p in paths if p in rules or p.startswith(tuple(r for r in rules if r.endswith("/")))]
    decisions = {r["uid"]: r for r in reviews if not r["dismissed"] and
                 r["state"] in ("APPROVED", "REQUEST_CHANGES", "CHANGES_REQUESTED")}
    approvals = [r for r in decisions.values() if r["state"] == "APPROVED" and not r["stale"]
                 and r["commit"] == head and r["uid"] != pr["user"]["id"] and r["login"] != author]
    objections = [r["id"] for r in decisions.values() if r["state"] != "APPROVED"]
    official = [r["id"] for r in approvals if r["official"] is True]
    owners = grants(policy, "owner_approvers", repo)
    consent = any(r["login"] in owners and not r["login"].startswith("reviewer-") for r in approvals)
    bots, clean = {}, True
    for login in BOTS:
        mine = [r for r in reviews if r["bot"] and r["login"] == login and
                r["state"] not in ("PENDING", "REQUEST_REVIEW")]
        current = [r for r in mine if r.get("marker_head") == head]
        if len(current) != 1 or any(r["chunks"] and r["commit"] == head for r in mine):
            clean = False
        for r in current:
            if (r["commit"] != head or r["verdict"] != "clean" or r.get("base", base) != base
                    or r.get("coverage", "full") != "full" or r["state"] not in ("COMMENT", "APPROVED")):
                clean = False
        # Keep the original snapshot's projection for a useful freeze diff.
        bots[login] = None
        if mine:
            last = mine[-1]
            bots[login] = {k: last.get(k) for k in
                           ("id", "state", "official", "commit", "marker_head", "verdict", "submitted")}
            bots[login]["at_head"] = last.get("marker_head") == head
    pending = [r["id"] for r in reviews if r["state"] == "PENDING"]
    hidden = total - len(reviews)
    blocks = {"draft": pr.get("draft", False), "pending review": pending or hidden, "veto": "no-automerge" in labels,
              "mergeability": pr["mergeable"] is not True, "author": author not in grants(policy, "merge_authors", repo),
              "guard": guarded and author in policy["unattended_authors"],
              "consent": (owner_paths or "owner-approval" in labels) and not consent,
              "objection": objections, "approvals": len(official) < 2, "verdicts": not clean,
              "CI": ci not in ("success", "pending")}
    return dict(repo=repo, number=number, title=pr["title"], author=author, head=head,
                base=base, base_sha=pr["base"]["sha"], draft=pr.get("draft", False), labels=labels,
                mergeable=pr["mergeable"], ci=ci, ci_contexts=len(contexts), ci_by_context=contexts,
                files=len(paths), paths=paths, guarded=guarded, owner_paths=owner_paths, bots=bots,
                updated=pr["updated_at"], reviews=reviews, raw_reviews=total, hidden_drafts=hidden,
                pending=pending, official=official, objections=objections,
                blocks=[k for k, v in blocks.items() if v])


def name(row):
    return f"{row['repo']}#{row['number']}"


def sweep(rows):
    result = {"ready": [], "pending_ci": []}
    for r in rows:
        if "blocks" in r:
            eligible = not r["blocks"]
        else:  # 2026-12-19 baseline predates the full review ledger.
            eligible = (not r["draft"] and r["mergeable"] is True and "no-automerge" not in r["labels"]
                        and not r["guarded"] and not r["owner_paths"]
                        and all(b and b["at_head"] and b["verdict"] == "clean" and b["official"]
                                and b["state"] == "APPROVED" for b in r["bots"].values()))
        if eligible and r["ci"] in ("success", "pending"):
            result["ready" if r["ci"] == "success" else "pending_ci"].append(name(r))
    return result


def compare(old, rows):
    before = old if isinstance(old, list) else old["prs"]
    a, b = ({name(r): r for r in side} for side in (before, rows))
    changed = {}
    for key in sorted(a.keys() & b.keys()):
        fields = sorted(f for f in a[key].keys() & b[key].keys() if a[key][f] != b[key][f])
        if fields:
            changed[key] = fields
    return dict(previous_open=len(a), previous_sweep=sweep(before), opened=sorted(b.keys() - a.keys()),
                gone=sorted(a.keys() - b.keys()), changed=changed)


def markdown(report):
    rows = report["prs"]
    lines = [f"# Freeze ledger ({len(rows)} open, {len(REPOS)} repositories)", "",
             "First sweep candidates pending owner and protection checks", ""]
    for k, names in report["first_sweep"].items():
        lines.append(f"- {k} — {', '.join(names) or 'none'}")
    if "diff" in report:
        lines.extend(["", "## Changes from previous snapshot", "", "    " +
                      json.dumps(report["diff"], indent=2).replace("\n", "\n    ")])
    lines.extend(["", "| PR | head → base | labels | CI | mergeable | hidden / pending | bot verdicts | "
                  "official IDs | objections | holds |", "|---|---|---|---|---|---|---|---|---|---|"])
    for r in rows:
        verdicts = [f"{v['login']} {v['id']} {v['verdict']}" for v in r["reviews"]
                    if v.get("marker_head") == r["head"]]
        cells = [name(r), f"{r['head']} → {r['base']} {r['base_sha']}", r["labels"], r["ci"], r["mergeable"],
                 f"{r['hidden_drafts']} / {r['pending']}", verdicts, r["official"], r["objections"], r["blocks"]]
        lines.append("| " + " | ".join(html.escape(str(c)).replace("|", "&#124;") for c in cells) + " |")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--policy", type=Path, required=True, help="reviewer policy gitea JSON")
    parser.add_argument("--diff", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    policy = json.loads(args.policy.read_text())
    if policy["v"] != 2 or set(policy["merge_personas"]) != {"claude", "codex"}:
        parser.error("expected v2 two-kind policy")
    limit = min(50, get("/settings/api")[0]["max_response_items"])
    if limit <= 0:
        parser.error("invalid Gitea page size")
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    rows = [ledger(repo, pr, limit, policy) for repo in REPOS
            for pr in pages(f"/repos/{repo}/pulls", limit, state="open")[0]]
    report = dict(utc=stamp, repos=REPOS, first_sweep=sweep(rows), prs=rows)
    if args.diff:
        report["diff"] = compare(json.loads(args.diff.read_text()), rows)
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"audit-{stamp}"
    path.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n")
    path.with_suffix(".md").write_text(markdown(report))
    print(path.with_suffix(".json"))


if __name__ == "__main__":
    main()
