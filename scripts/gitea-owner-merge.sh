#!/usr/bin/env bash
# gitea-owner-merge.sh REPO PR FULL_HEAD_SHA [--base BRANCH] [--approve-pin] [--execute | --dry-run] - merge an
# owner-gated PR in cchifor/REPO with a one-shot owner token. The procedure around it:
# docs/runbooks/owner-credentials.md.
#
# --base BRANCH is the base the PR must target, main by default. For relay only it may be a release line
# `release/v<major>.<minor>` (a Relay release-preparation PR, prepare/vX.Y.Z -> release/vX.Y;
# docs/runbooks/relay-image-signing.md). A dry run and an --execute run with the same arguments judge the same base.
#
# A DRY RUN BY DEFAULT. Without --execute it runs ONE pass of the credential-free gate below, prints what it would
# do, and exits: it never calls kubectl, never mints, comments, re-runs or merges, and never waits.
#
# Owner-only Gitea operations (merging a PR that touches owner-protected files, posting `approve-pin`) are
# automated (auth-hardening plan, ruling R13, 2026-10-07): no standing owner credential exists. Each run mints
# a token for the site-admin owner `chifor` inside the Gitea pod (cluster-admin `kubectl exec`), uses it for
# one operation and deletes it from the database at once.
#
# 1. THE GATE runs with NO owner credential (routine reads as workstation-bot through scripts/gitea-api.sh):
#    - the PR is open, not merged, not a draft or WIP, its head is still FULL_HEAD_SHA, and its base is the
#      --base BRANCH (main unless given). Any other base is refused, on every gate pass;
#    - reviewer-claude's and reviewer-codex's latest non-dismissed review AT that head is APPROVED;
#    - every pattern in scripts/owner-ops/required-contexts-REPO.txt matches a context that passed (success or
#      skipped) in the COMBINED status, read page by page until an empty page (the raw /statuses list pages
#      unreliably past 250 entries), and NO context at the head failed or is pending: force_merge bypasses
#      every branch-protection check, so this gate is the only one left;
#    - the live protection of BRANCH (GET /branches/BRANCH, readable without admin; read once, before the first
#      gate pass) requires nothing the file lacks; relay's file covers main and its release lines alike. A release
#      line must also read `protected: true`, as the image signer requires (scripts/relay-image-sign.py).
#    - into a release line only: the PR is a release PR for it, its head ref prepare/vX.Y.<patch> with the line's
#      own X.Y. Every pattern in scripts/owner-ops/release-contexts-REPO.txt (relay: the release workflow's dry run)
#      must be PRESENT at the head with status success: missing or pending waits, skipped or failed refuses.
#      Release PRs normally merge through the review bots; this script is the fallback when they have not.
#    While contexts are pending or missing it waits, still without a credential, re-running the whole gate
#    on every poll (OWNER_MERGE_MAX_POLLS x OWNER_MERGE_POLL_SECONDS, default 120 x 30 s).
#    - a PR that a workflow opened with its own token (author gitea-actions), or whose head commit a workflow pushed (the
#      generated files of relay-agent-site-render), has no check at all: Gitea starts no workflow for that token. With
#      --execute the script starts them itself, once: it closes and reopens the PR as workstation-bot, whose events do
#      start them at the same head, and then waits for the real results. It posts no status: anybody who may write can
#      post any name, so a posted one proves nothing. A dry run only says so.
#    - ailab only, a PR that approves a plan (branch relay-agent/approve-*): the last run of relay-agent-plan-review on
#      main succeeded and started at most 20 minutes ago. That run closes or replaces an approval whose plan is no longer
#      the one that waits, so without a fresh one nobody knows. Until then the script waits, as for a check.
#    - platform only, in every mode: the W8 fleet-pin hold (scripts/fleet_pin_hold.py, ailab#2191), read from
#      scripts/owner-ops/w8-fleet-pin-hold.json on ailab main. Armed or released, it logs one line and changes
#      nothing. Active, it refuses a PR that moves a fleet pin to an image built after the frozen point unless the
#      commit is allow-listed or the PR is the designated W8 fleet pin. In every PR, the W8 fleet pin included,
#      each changed digest's image must carry the pin's provenance as its OCI revision label (registry.chifor.me,
#      read anonymously), and a changed platform image reference that is not a digest is refused. It runs before the first gate pass (dry run included) and
#      again right before each mint, so a hold activated during a wait still stops the run.
# 2. THE OWNER OPERATION, only with --execute and only after the gate passes. The token lives in a shell variable, goes to the fixed
#    origin only on curl's STDIN (`-q ... -H @-`), never in an argument, never printed. A trap on
#    EXIT/INT/TERM/HUP deletes it by name; the script then proves it dead (gone from the database, and its next
#    use answers 401) and lists the owner's remaining tokens by name.
#    - plain merge first; force_merge ONLY after Gitea's "Changed protected files" refusal, and only when a fresh
#      read of the PR says its base is main. Into a release line that refusal stops the run (exit 4): there the
#      protected files are Relay's signing-key list and cosign verifier;
#    - THE BASE IS NOT ATOMIC. Gitea's merge API has no expected-base condition (head_commit_id pins only the
#      head), so a PR retargeted at the wrong moment could be merged into another branch. The script narrows that
#      window to one read and one POST: right before EACH merge POST (the force_merge retry included) it reads the
#      PR again and requires the expected base, FULL_HEAD_SHA and (into a release line) a release PR, and after the
#      merge it reads the PR back and stops with exit 7 if the merge landed elsewhere. The same residual window
#      has always existed on main.
#    - Every read after the mint (those re-reads and the read-back) has a deadline, OWNER_MERGE_HELD_READ_SECONDS
#      (default 60 s, timeout(1)), so a stalled forge cannot hold back the revocation. A re-read with no answer
#      refuses the POST (exit 4); a read-back with no answer leaves the merge unverified (exit 8).
#    - --approve-pin (platform's owner-ack gate): when CI / owner-ack failed and nothing else did, token 1
#      posts `approve-pin FULL_HEAD_SHA`, re-runs the failed jobs of the owner-ack run and is deleted; the
#      script waits WITHOUT a token until every context passes, then token 2 merges. If owner-ack is already
#      green, no pin is posted. A token is never held across a wait.
# Exit: 0 merged (dry run: the gate passes now); 2 bad input (or no contexts file for REPO); 3 refused by the
# gate, nothing more minted; 4 the owner operation failed (its token deleted); 5 a deletion was NOT
# confirmed: delete that token now (after an HTTP 200 merge it also says the merge SUCCEEDED, destination
# UNVERIFIED); 6 dry run only: checks are still pending or missing (an --execute run would wait); 7 MERGED, but the
# PR reads back with another base (or head) than expected: inspect that merge now (token deleted); 8 MERGED (HTTP
# 200), destination UNVERIFIED: the read-back failed or did not read as merged (token deleted): read the PR now.
#   scripts/gitea-owner-merge.sh platform 2138 8f9c07439418a66197025f5685a51b948ef191af             # dry run
#   scripts/gitea-owner-merge.sh platform 2138 8f9c07439418a66197025f5685a51b948ef191af --execute
#   scripts/gitea-owner-merge.sh platform 2149 8a8daed88aa05197de65bfd2d97af00aa740f250 --approve-pin --execute
#   scripts/gitea-owner-merge.sh relay 1010 d1a64467eff599aa8db41d291d5c2e7be2e96b41 --base release/v0.26   # dry run
set -uo pipefail
set +x # never trace: a traced assignment would print the token

ORIGIN="https://git.chifor.me/api/v1"
ORG="cchifor"
OWNER="chifor"
KCTX="admin@ai"
HERE=$(cd "$(dirname "$0")" && pwd)
REGISTRY="https://registry.chifor.me" # read anonymously, by the fleet-pin hold only
OCI_ACCEPT="application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"
POLL_SECONDS=${OWNER_MERGE_POLL_SECONDS:-30}
MAX_POLLS=${OWNER_MERGE_MAX_POLLS:-120}
HELD_READ_SECONDS=${OWNER_MERGE_HELD_READ_SECONDS:-60} # deadline of each read made after the mint (get_held)

ts() { date -u +%H:%M:%SZ; }
log() { echo "[$(ts)] $*"; }
stop() { local code=$1; shift; echo "[$(ts)] STOP: $*" >&2; exit "$code"; }

USAGE="usage: gitea-owner-merge.sh REPO PR FULL_HEAD_SHA [--base BRANCH] [--approve-pin] [--execute | --dry-run]"
POS=(); PIN=""; EXECUTE=""; DRY=""; BASE=""; BASE_SET=""
while [ $# -gt 0 ]; do
  case $1 in
    --approve-pin) PIN=1 ;;
    --execute) EXECUTE=1 ;;
    --dry-run) DRY=1 ;;
    --base)
      [ $# -ge 2 ] || stop 2 "--base needs a branch; $USAGE"
      [ -z "$BASE_SET" ] || stop 2 "--base given twice"
      BASE=$2; BASE_SET=1; shift ;;
    -*) stop 2 "unknown option $1; $USAGE" ;;
    *) POS+=("$1") ;;
  esac
  shift
done
[ ${#POS[@]} -eq 3 ] || stop 2 "$USAGE"
[ -z "$EXECUTE" ] || [ -z "$DRY" ] || stop 2 "--execute and --dry-run exclude each other"
REPO=${POS[0]}; PR=${POS[1]}; HEAD_SHA=${POS[2]}
{ [[ "$REPO" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] && [[ "$REPO" != *..* ]]; } || stop 2 "REPO must be a repository name in $ORG"
[[ "$PR" =~ ^[1-9][0-9]*$ ]] || stop 2 "PR must be a pull request number"
[[ "$HEAD_SHA" =~ ^[0-9a-f]{40}$ ]] || stop 2 "give the full 40-hex (lowercase) head sha"
# The base the PR must target: main, or for relay only a release line (the same rule as base_refusal in gate.py).
[ -n "$BASE_SET" ] || BASE=main
{ [ "$BASE" = main ] || { [ "$REPO" = relay ] && [[ "$BASE" =~ ^release/v[0-9]+\.[0-9]+$ ]]; }; } \
  || stop 2 "--base must be main, or for relay a release line release/v<major>.<minor>"
{ [[ "$POLL_SECONDS" =~ ^[0-9]+$ ]] && [[ "$MAX_POLLS" =~ ^[1-9][0-9]*$ ]] && [[ "$HELD_READ_SECONDS" =~ ^[1-9][0-9]*$ ]]; } \
  || stop 2 "OWNER_MERGE_POLL_SECONDS, OWNER_MERGE_MAX_POLLS and OWNER_MERGE_HELD_READ_SECONDS must be whole numbers"
CONTEXTS="$HERE/owner-ops/required-contexts-$REPO.txt"
[ -f "$CONTEXTS" ] || stop 2 "no $CONTEXTS: record $ORG/$REPO's required contexts first (none is still a file)"
# A release line also needs the contexts in release-contexts-REPO.txt, each PRESENT at the head with status success
# (relay: the release workflow's dry run). It is a separate name so no repository's contexts file can be mistaken for it.
RELEASE_CONTEXTS=""
if [ "$BASE" != main ]; then
  RELEASE_CONTEXTS="$HERE/owner-ops/release-contexts-$REPO.txt"
  [ -f "$RELEASE_CONTEXTS" ] || stop 2 "no $RELEASE_CONTEXTS: record what a $ORG/$REPO release must have passed first"
fi
# The reads made after the mint run under timeout(1), so the script refuses to start an --execute run without it.
[ -z "$EXECUTE" ] || timeout -k 1 5 true >/dev/null 2>&1 || stop 2 "--execute needs a working timeout(1) (GNU coreutils)"

PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import json' >/dev/null 2>&1; then PY=$c; break; fi
done
[ -n "$PY" ] || stop 2 "no working python3 or python"
py() { "$PY" "$@" | tr -d '\r'; } # Windows Python ends lines with CRLF

WORK=$(mktemp -d) || stop 2 "mktemp failed"
NAME=""   # the live owner token's name, set BEFORE the mint so the trap can always delete it
TOKEN=""  # its value: never printed, never an argument
DB_POD=""
STARTED="" # the checks of a workflow's PR were started, which is done once
CLOSED=""  # this script may have closed the PR and has not opened it again yet
on_exit() {
  local rc=$?
  # A second INT/TERM/HUP must not abort the revocation (its kubectl children inherit the ignore).
  trap '' INT TERM HUP
  [ -z "$CLOSED" ] || set_state open || rc=3
  revoke || rc=5
  rm -rf "$WORK"
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

kube() { kubectl --context "$KCTX" "$@"; }

# get PATH OUT: a routine read as workstation-bot (gitea-api.sh refuses any other identity); the body -> OUT. A failed
# read leaves its first line (`HTTP 404`, ...) in READ_ERR.
get() {
  local r
  if ! r=$(bash "$HERE/gitea-api.sh" GET "$1" 2>&1); then
    READ_ERR=$(printf '%s\n' "$r" | head -1)
    log "read failed: GET $1: $READ_ERR"
    return 1
  fi
  printf '%s\n' "$r" | sed 1d > "$2"
}

# get_held PATH OUT: `get` under an overall deadline (OWNER_MERGE_HELD_READ_SECONDS, default 60 s; TERM, then KILL
# 5 s later, to the read's whole process group), for the reads made after a mint: the re-reads before a merge POST
# and the read-back. A stalled forge must not hold back the token's revocation. No answer in time is a failed read.
get_held() {
  local r rc=0
  r=$(timeout -k 5 "$HELD_READ_SECONDS" bash "$HERE/gitea-api.sh" GET "$1" 2>&1) || rc=$?
  if [ "$rc" -ne 0 ]; then
    case $rc in
      124|137) READ_ERR="no answer within ${HELD_READ_SECONDS}s" ;;
      *) READ_ERR=$(printf '%s\n' "$r" | head -1) ;;
    esac
    log "read failed: GET $1: $READ_ERR"
    return 1
  fi
  printf '%s\n' "$r" | sed 1d > "$2"
}

# get_pages PATH OUT: every page (limit=50) of a list endpoint until an empty one, one JSON document per line.
get_pages() {
  local p n
  : > "$2"
  for p in $(seq 1 40); do
    get "$1?limit=50&page=$p" "$WORK/page" || return 1
    n=$(py -c 'import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
print(len(d if isinstance(d, list) else (d.get("statuses") or [])))' "$WORK/page") || return 1
    [ "$n" -gt 0 ] || return 0
    { tr -d '\r\n' < "$WORK/page"; echo; } >> "$2"
  done
  READ_ERR="more than 40 pages"
  log "more than 40 pages at $1"
  return 1
}

# reg_get PATH OUT: an anonymous read from the image registry for the fleet-pin hold. No credential of any kind is
# sent; the body lands in OUT byte for byte (the hold checks it against its digest). -q FIRST, https only, no
# redirects, as for the owner calls. A failed read leaves `HTTP <code>` in READ_ERR.
reg_get() {
  local code
  code=$(curl -q --proto =https --max-redirs 0 -sS --max-time 60 -o "$2" -w '%{http_code}' -H "Accept: $OCI_ACCEPT" \
    "$REGISTRY$1") || code=000
  [ "$code" = 200 ] && return 0
  READ_ERR="HTTP $code"
  log "registry read failed: GET $1: $READ_ERR"
  return 1
}

# hold_gate: one credential-free evaluation of the W8 fleet-pin hold for this platform PR. scripts/fleet_pin_hold.py
# reads only files: it asks for reads (`GET|PAGES|REG NAME PATH`), which go through `get`, `get_pages` and `reg_get`,
# and is run again until it prints its verdict into HOLD: OFF (armed or released) | OK | REFUSE <why> | READFAIL <why>.
hold_gate() {
  local out kind name path
  HOLD="REFUSE the fleet-pin hold reached no verdict"
  rm -rf "$WORK/hold" && mkdir "$WORK/hold" || { HOLD="READFAIL cannot create $WORK/hold"; return; }
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    out=$(py "$HERE/fleet_pin_hold.py" "$WORK/hold" "$PR" "$HEAD_SHA") \
      || { HOLD="REFUSE the fleet-pin hold evaluation failed"; return; }
    case $out in GET\ *|PAGES\ *|REG\ *) ;; *) HOLD=$out; return ;; esac
    while read -r kind name path <&3; do
      READ_ERR=""
      case $kind in
        PAGES) get_pages "$path" "$WORK/hold/$name" ;;
        REG) reg_get "$path" "$WORK/hold/$name" ;;
        *) get "$path" "$WORK/hold/$name" ;;
      esac || { rm -f "$WORK/hold/$name"; printf '%s\n' "${READ_ERR:-read failed}" > "$WORK/hold/$name.failed"; }
    done 3<<< "$out"
  done
}

# hold_or_stop [NOTE]: a platform PR passes the fleet-pin hold before anything is minted for it, in every mode (owner-ack
# can be green without --approve-pin). The verdict is logged; a refusal or a failed read stops with exit 3.
hold_or_stop() {
  [ "$REPO" = platform ] || return 0
  hold_gate
  case $HOLD in
    OFF\ *|OK\ *) log "fleet-pin hold${1:-}: ${HOLD#* }" ;;
    READFAIL\ *) stop 3 "fleet-pin hold${1:-}: a read failed: ${HOLD#READFAIL }; nothing (more) minted, run again" ;;
    *) stop 3 "fleet-pin hold${1:-}: ${HOLD#REFUSE }" ;;
  esac
}

# The gate's judgement, from the files the reads above saved. One verdict line:
#   OK <summary> | WAIT <summary> | START <summary> | REFUSE <reason> | PIN <run id> <owner-ack status ids> <summary>
# START: a workflow made the PR or its head, and no pull request check has reported, so none runs until somebody else's event.
# PIN (pin mode only): everything else passed, owner-ack failed (and ci-gate, which aggregates it).
# Modes: drift (a branch's protection), strict|pin (the gate), fresh (right before a merge POST), readback (after).
cat > "$WORK/gate.py" <<'PY'
import datetime, fnmatch, json, re, sys

BOTS = ("reviewer-claude", "reviewer-codex")
ACTIONS_USER = "gitea-actions"  # whose events Gitea ignores: the user of every workflow's own token
# The author of a commit that a workflow makes (scripts/relay_agent_forge.py, relay-agent-site-render.yaml). Anybody can
# write this name into a commit: all it does here is that the real checks are started.
AUTOMATION = "relay-agent-automation@noreply.invalid"
REVIEW_MINUTES = 20  # relay-agent-plan-review starts every 15 minutes
ACK = "CI / owner-ack*"
PIN_TOLERATED = (ACK, "CI / ci-gate*")
# Relay cuts a release as a PR from prepare/vX.Y.Z into its protected release line (relay-release-protection.ops);
# the image signer signs only a tag on such a PR's merge commit. Every other PR, in every repo, targets main. A
# release PR comes from the line's own prepare branch (the same X.Y).
RELEASE_LINE = re.compile(r"release/v([0-9]+)\.([0-9]+)")
PREPARE = re.compile(r"prepare/v([0-9]+)\.([0-9]+)\.([0-9]+)")
RELEASE_REPOS = ("relay",)


def verdict(word, text):
    print(f"{word} {text}")
    sys.exit(0)


def base_refusal(repo, base):
    """Why REPO's PR may not target BASE, or None: main for every repo, release/v<major>.<minor> for relay only."""
    if base == "main":
        return None
    line = isinstance(base, str) and RELEASE_LINE.fullmatch(base) is not None
    if line and repo in RELEASE_REPOS:
        return None
    if line:
        return (f"the PR targets {base}, not main: a release/v<major>.<minor> base is allowed for "
                f"{', '.join(RELEASE_REPOS)} only, not {repo}")
    return f"the PR targets {base}, not " + ("main or release/v<major>.<minor>" if repo in RELEASE_REPOS else "main")


def base_mismatch(repo, base, expected):
    """Why REPO's PR, whose live base is BASE, may not be merged into EXPECTED (the --base), or None."""
    why = base_refusal(repo, base)
    if why:
        return why
    if base != expected:
        return f"the PR targets {base}, not the expected base {expected} (give --base {base} if that is the target)"
    return None


def release_ineligible(pr, expected):
    """For a release line EXPECTED, why PR is not a release PR for it, or None (always None for main)."""
    line = RELEASE_LINE.fullmatch(expected)
    if not line:
        return None
    ref = (pr.get("head") or {}).get("ref")
    prep = PREPARE.fullmatch(ref) if isinstance(ref, str) else None
    if not prep or prep.group(1, 2) != line.group(1, 2):
        return (f"a release PR into {expected} comes from prepare/v{line.group(1)}.{line.group(2)}.<patch>, "
                f"not from {ref}")
    return None


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def docs(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def required(path):
    with open(path, encoding="utf-8") as f:
        lines = [line.strip() for line in f.read().replace("\r", "").split("\n")]
    return [line for line in lines if line and not line.startswith("#")]


def matches(ctx, patterns):
    return any(fnmatch.fnmatchcase(ctx, p) for p in patterns)


def review_not_fresh(answer):
    """Why the runs of relay-agent-plan-review on main do not say that this approval's plan still waits, or None."""
    runs = sorted(answer.get("workflow_runs") or [], key=lambda run: run.get("id") or 0)
    if not runs:
        return "relay-agent-plan-review has never run on main"
    run = runs[-1]
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return f"the last relay-agent-plan-review (run {run.get('id')}) is {run.get('conclusion') or run.get('status')}, not success"
    try:
        started = datetime.datetime.fromisoformat(str(run.get("started_at")).replace("Z", "+00:00"))
        age = (datetime.datetime.now(datetime.timezone.utc) - started).total_seconds() / 60
    except (TypeError, ValueError):
        return f"relay-agent-plan-review (run {run.get('id')}) does not say when it started"
    if not -5 <= age <= REVIEW_MINUTES:
        return f"the last relay-agent-plan-review (run {run.get('id')}) started {age:.0f} minutes ago, at most {REVIEW_MINUTES} are allowed"
    return None


mode = sys.argv[1]
req = required(sys.argv[2])
if mode == "drift":
    branch, b = sys.argv[3], load(sys.argv[4])
    if b.get("name") != branch:
        verdict("REFUSE", f"the protection read for {branch} answered for {b.get('name')}")
    if branch != "main" and b.get("protected") is not True:
        verdict("REFUSE", f"{branch} is not a protected branch (protected={b.get('protected')}): the image signer "
                "signs only a merge into a protected release line")
    live = (b.get("status_check_contexts") or []) if b.get("enable_status_check") else []
    lacking = [c for c in live if c not in req]
    if lacking:
        verdict("REFUSE", f"the live protection of {branch} requires context(s) the contexts file lacks: "
                + ", ".join(lacking) + " (update scripts/owner-ops/ first)")
    verdict("OK", f"{branch} requires {len(live)} context(s), all in the contexts file")

repo, expected, head, pr = sys.argv[3], sys.argv[4], sys.argv[5], load(sys.argv[6])
# fresh: the PR read again right before a merge POST. OK <its live base> only for an open PR at the head and the
# expected base (Gitea's merge API takes no expected base, so this read is the last check before the POST).
if mode == "fresh":
    if pr.get("merged") or pr.get("state") != "open":
        verdict("REFUSE", "the PR is " + ("already merged" if pr.get("merged") else str(pr.get("state"))))
    why = base_mismatch(repo, (pr.get("base") or {}).get("ref"), expected) or release_ineligible(pr, expected)
    if why:
        verdict("REFUSE", why)
    if (pr.get("head") or {}).get("sha") != head:
        verdict("REFUSE", f"head moved: {(pr.get('head') or {}).get('sha')} != {head}")
    verdict("OK", pr["base"]["ref"])
# readback: the PR after a merge that answered 200. OK <merge commit> | MISMATCH <what landed where>.
if mode == "readback":
    sha, base, cur = pr.get("merge_commit_sha"), (pr.get("base") or {}).get("ref"), (pr.get("head") or {}).get("sha")
    if not pr.get("merged") or not sha:
        verdict("REFUSE", "the merge answered 200 but the PR does not read as merged")
    if base != expected or cur != head:
        verdict("MISMATCH", f"merged as {sha} into {base} at head {cur}, NOT into the expected {expected} at {head}")
    verdict("OK", sha)

reviews, statuses = docs(sys.argv[7]), docs(sys.argv[8])
# a release line's own contexts (release-contexts-REPO.txt): each must be PRESENT and SUCCEED; skipped is not enough
strict = required(sys.argv[9]) if len(sys.argv) > 9 and sys.argv[9] else []

if pr.get("merged"):
    verdict("REFUSE", "the PR is already merged")
if pr.get("state") != "open":
    verdict("REFUSE", f"the PR is {pr.get('state')}")
# Gitea sets draft for its own prefixes (WIP:, [WIP]); any title starting with the word WIP is refused too.
if pr.get("draft") or re.match(r"\s*[\[(]?\s*WIP\b", pr.get("title") or "", re.I):
    verdict("REFUSE", "the PR is a draft or WIP")
why = base_mismatch(repo, (pr.get("base") or {}).get("ref"), expected) or release_ineligible(pr, expected)
if why:
    verdict("REFUSE", why)
cur = (pr.get("head") or {}).get("sha")
if cur != head:
    verdict("REFUSE", f"head moved: {cur} != {head}")

last = {}
for page in reviews:
    for r in page:
        login = (r.get("user") or {}).get("login")
        if login in BOTS and r.get("commit_id") == head and not r.get("dismissed"):
            if login not in last or (r.get("id") or 0) > (last[login].get("id") or 0):
                last[login] = r
rv = " ".join(f"{b}={last[b]['state'] if b in last else 'none'}" for b in BOTS)
if any(b not in last or last[b].get("state") != "APPROVED" for b in BOTS):
    verdict("REFUSE", f"both bots must approve the head: {rv}")

latest = {}
for page in statuses:
    for s in page.get("statuses") or []:
        c = s.get("context")
        if c not in latest or (s.get("id") or 0) > (latest[c].get("id") or 0):
            latest[c] = s
klass = {c: {"success": "ok", "skipped": "ok", "pending": "pending"}.get(s.get("status"), "failed")
         for c, s in latest.items()}


def worst(ctxs):
    states = [klass[c] for c in ctxs]
    if not states:
        return "missing"
    return next(w for w in ("failed", "pending", "ok") if w in states)


failed = sorted(c for c, k in klass.items() if k == "failed")
pending = sorted(c for c, k in klass.items() if k == "pending")
missing = [p for p in req + strict if not any(fnmatch.fnmatchcase(c, p) for c in latest)]
acks = sorted(c for c in latest if fnmatch.fnmatchcase(c, ACK))
ack = worst(acks) if acks else "absent"
summary = (f"{rv}; required: " + (", ".join(f"{p}={worst([c for c in latest if fnmatch.fnmatchcase(c, p)])}"
                                             for p in req) or "none")
           + "".join(f"; release: {p}=" + (",".join(sorted({latest[c].get('status') or '?' for c in latest
                                                              if fnmatch.fnmatchcase(c, p)})) or "missing")
                     for p in strict)
           + f"; owner-ack={ack}; {len(latest)} contexts")
# a release context that reported anything but success or pending (skipped included) refuses outright
not_passed = sorted(c for p in strict for c in latest
                    if fnmatch.fnmatchcase(c, p) and latest[c].get("status") not in ("success", "pending"))
if not_passed:
    verdict("REFUSE", "a release needs its release context(s) to have succeeded at the head: "
            + ", ".join(f"{c}={latest[c].get('status')}" for c in not_passed) + " | " + summary)

if mode == "pin" and ack in ("failed", "pending"):
    other = [c for c in failed if not matches(c, PIN_TOLERATED)]
    if other:
        verdict("REFUSE", "failed: " + ", ".join(other) + " | " + summary)
    if pending or missing:
        verdict("WAIT", summary)
    runs = sorted({m.group(1) for c in acks
                   for m in [re.search(r"/actions/runs/(\d+)/", latest[c].get("target_url") or "")] if m})
    if len(runs) != 1:
        verdict("REFUSE", f"cannot tell the owner-ack run from its target_url ({runs}) | {summary}")
    verdict("PIN", f"{runs[0]} {','.join(str(latest[c].get('id')) for c in acks)} {summary}")

if failed:
    hint = " (owner-ack failed: pass --approve-pin if the acknowledgement is intended)" \
        if ack == "failed" and mode != "pin" else ""
    verdict("REFUSE", "failed: " + ", ".join(failed) + hint + " | " + summary)
by_workflow = (pr.get("user") or {}).get("login") == ACTIONS_USER \
    or ((load(sys.argv[10]).get("commit") or {}).get("author") or {}).get("email") == AUTOMATION
if by_workflow and not any(c.endswith(" (pull_request)") for c in latest):
    verdict("START", "no pull request check has started: a workflow made this PR or its last commit | " + summary)
if pending or missing:
    verdict("WAIT", summary + (" | missing: " + ", ".join(missing) if missing else ""))
if len(sys.argv) > 11:
    why = review_not_fresh(load(sys.argv[11]))
    if why:
        verdict("WAIT", f"{why} | {summary}")
if mode == "pin" and ack == "absent":
    verdict("REFUSE", "--approve-pin given, but the head has no CI / owner-ack context | " + summary)
verdict("OK", summary)
PY

# gate MODE: one credential-free pass; sets VERDICT (READFAIL when a read failed, so no verdict was reached).
gate() {
  local runs=() ref=""
  if get "/repos/$ORG/$REPO/pulls/$PR" "$WORK/pr.json" \
    && get_pages "/repos/$ORG/$REPO/pulls/$PR/reviews" "$WORK/reviews.jsonl" \
    && get_pages "/repos/$ORG/$REPO/commits/$HEAD_SHA/status" "$WORK/status.jsonl" \
    && { [ -s "$WORK/commit.json" ] || get "/repos/$ORG/$REPO/git/commits/$HEAD_SHA" "$WORK/commit.json"; } \
    && ref=$(py -c 'import json, sys
print((json.load(open(sys.argv[1], encoding="utf-8")).get("head") or {}).get("ref") or "")' "$WORK/pr.json") \
    && case $REPO/$ref in
      ailab/relay-agent/approve-*)
        runs=("$WORK/runs.json")
        get "/repos/$ORG/$REPO/actions/workflows/relay-agent-plan-review.yaml/runs?branch=main&limit=5" "$WORK/runs.json" ;;
    esac; then
    VERDICT=$(py "$WORK/gate.py" "$1" "$CONTEXTS" "$REPO" "$BASE" "$HEAD_SHA" "$WORK/pr.json" \
      "$WORK/reviews.jsonl" "$WORK/status.jsonl" "$RELEASE_CONTEXTS" "$WORK/commit.json" ${runs[@]+"${runs[@]}"}) \
      || VERDICT="REFUSE the gate evaluation failed"
  else
    VERDICT="READFAIL a gate read failed"
  fi
}

# set_state closed|open: close or open the PR as workstation-bot. The answer of the call proves nothing (a redirect counts
# as one, and a call without an answer may have been done), so the PR is read back. Both have the deadline of get_held: a forge
# that hangs must not leave the PR closed. Opening is tried three times: a PR that stays closed would look like a decision.
set_state() {
  local i r now
  printf '{"state":"%s"}' "$1" > "$WORK/state.json"
  [ "$1" = open ] || CLOSED=1 # before the call: an answer that is lost may be of a close that happened
  for i in 1 2 3; do
    r=$(timeout -k 5 "$HELD_READ_SECONDS" bash "$HERE/gitea-api.sh" PATCH "/repos/$ORG/$REPO/pulls/$PR" "$WORK/state.json" 2>&1)
    now=""
    get_held "/repos/$ORG/$REPO/pulls/$PR" "$WORK/now.json" && now=$(py -c 'import json, sys
print(json.load(open(sys.argv[1], encoding="utf-8")).get("state"))' "$WORK/now.json")
    if [ "$now" = "$1" ]; then
      [ "$1" != open ] || CLOSED=""
      return 0
    fi
    [ "$1" = open ] || break
    [ "$i" = 3 ] || sleep "$POLL_SECONDS"
  done
  log "the PR could not be set to $1: $(printf '%s\n' "${r:-no answer}" | head -1); it reads as ${now:-unreadable}"
  return 1
}

# start_checks: the event that starts the checks of a workflow's PR, once per run of this script.
start_checks() {
  [ -z "$STARTED" ] || return 0
  [ -n "$EXECUTE" ] || stop 4 "internal error: start_checks without --execute"
  STARTED=1
  log "a workflow made this PR or its last commit and Gitea started no check for it: closing and reopening it as workstation-bot"
  set_state closed || stop 3 "the checks of this PR could not be started; nothing minted"
  set_state open || { CLOSED=""; stop 3 "THE PR IS CLOSED and could not be reopened. Look for a newer PR of the same branch: go on with that one. Without one, reopen it and run this again; nothing minted"; }
}

# wait_gate MODE [STALE_ACK_IDS]: run the gate until it passes, holding NO owner token. After a pin, PIN with the
# same owner-ack status ids is the old failure not yet re-run (keep waiting); with new ids it failed again. A
# failed read is retried on the next poll (no credential is held), up to 3 in a row.
wait_gate() {
  local mode=$1 stale=${2:-} i readfails=0
  for i in $(seq 1 "$MAX_POLLS"); do
    gate "$mode"
    case $VERDICT in
      READFAIL\ *)
        readfails=$((readfails + 1))
        [ "$readfails" -lt 3 ] || stop 3 "$readfails gate reads in a row failed; nothing (more) minted"
        log "a gate read failed ($readfails in a row); retrying on the next poll" ;;
      OK\ *) return 0 ;;
      PIN\ *)
        [ -z "$stale" ] && return 0
        [ "$(printf '%s' "$VERDICT" | cut -d' ' -f3)" = "$stale" ] \
          || stop 3 "owner-ack failed again after the approve-pin: ${VERDICT#PIN }" ;;
      START\ *) start_checks ;;
      WAIT\ *) ;;
      *) stop 3 "${VERDICT#REFUSE }" ;;
    esac
    [[ "$VERDICT" == READFAIL\ * ]] || readfails=0
    [ $((i % 10)) -eq 1 ] && log "waiting: ${VERDICT#* }"
    [ "$i" -lt "$MAX_POLLS" ] && sleep "$POLL_SECONDS"
  done
  stop 3 "not green after $MAX_POLLS polls: ${VERDICT#* }"
}

# mint PURPOSE: a fresh owner token into TOKEN. NAME is set FIRST, so the trap deletes the token by name even if
# the mint is interrupted or prints something that is not a token. The pods are looked up per mint (failover).
mint() {
  local gitea_pod
  [ -n "$EXECUTE" ] || stop 4 "internal error: mint without --execute"
  gitea_pod=$(kube -n gitea get pod -l app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea \
    --field-selector=status.phase=Running -o name 2>/dev/null | head -1)
  DB_POD=$(kube -n databases get pod -l cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary -o name 2>/dev/null \
    | head -1)
  gitea_pod=${gitea_pod#pod/}; DB_POD=${DB_POD#pod/}
  if [ -z "$gitea_pod" ] || [ -z "$DB_POD" ]; then
    log "cannot find the Gitea pod or the infra-pg primary; nothing minted"
    return 1
  fi
  NAME="owner-op-$REPO-$PR-$1-$(date -u +%Y%m%d%H%M%S)"
  TOKEN=$(kube -n gitea exec "$gitea_pod" -c gitea -- gitea admin user generate-access-token --username "$OWNER" \
    --token-name "$NAME" --scopes write:issue,write:repository --raw 2>/dev/null | tr -d '\r\n')
  if ! [[ "$TOKEN" =~ ^[0-9a-f]{40}$ ]]; then
    TOKEN=""
    log "owner token $NAME: the mint did not return a token"
    return 1
  fi
  log "owner token $NAME minted"
}

# owner_call METHOD PATH [BODY_FILE]: the HTTP status on stdout ("000" on a transport failure), the body in
# $WORK/resp. Same transport rules as gitea-api.sh: -q FIRST (no ~/.curlrc can add tracing or URLs), https only,
# no redirects, the header on stdin.
owner_call() {
  local code args=(-q --proto =https --max-redirs 0 -sS -o "$WORK/resp" -w '%{http_code}' -X "$1" -H @-)
  [ -n "$EXECUTE" ] || stop 4 "internal error: owner call without --execute"
  [ -n "${3:-}" ] && args+=(-H 'Content-Type: application/json' --data-binary "@$3")
  : > "$WORK/resp"
  code=$(printf 'Authorization: token %s\n' "$TOKEN" | curl "${args[@]}" "$ORIGIN$2") || code=000
  echo "$code"
}

psql_gitea() { kube -n databases exec -i "$DB_POD" -c postgres -- psql -U postgres -d gitea -tA -v ON_ERROR_STOP=1 -f -; }

# revoke: delete the live owner token by NAME, then prove it dead: the database no longer lists it and (when the
# value is known) its next use answers 401. Returns 1, loudly, when either proof fails.
revoke() {
  [ -n "$NAME" ] || return 0
  local name=$NAME code="(no token value)" left bad=""
  printf "delete from access_token where uid=(select id from \"user\" where name='%s') and name='%s';\n" \
    "$OWNER" "$name" | psql_gitea >/dev/null 2>&1
  left=$(printf "select coalesce(string_agg(name, ',' order by id), '') from access_token where uid=(select id from \"user\" where name='%s');\n" \
    "$OWNER" | psql_gitea 2>/dev/null | tr -d '\r') || left="<unreadable>"
  if [ -n "$TOKEN" ]; then
    code=$(owner_call GET /user)
    [ "$code" = 401 ] || bad="its next use answered HTTP $code"
  fi
  NAME=""; TOKEN=""
  case ",$left," in *",$name,"*|",<unreadable>,") bad="${bad:+$bad; }the database still lists it (or could not be read)" ;; esac
  log "owner token $name deleted: next use -> HTTP $code; $OWNER tokens now: ${left:-none}"
  if [ -n "$bad" ]; then
    echo "[$(ts)] REVOCATION NOT CONFIRMED for owner token $name: $bad. Delete it now on the infra-pg primary" \
      "(delete from access_token where name='$name';) and check GiteaOwnerTokenStanding." >&2
    return 1
  fi
}

MODE=strict; [ -n "$PIN" ] && MODE=pin
if [ -n "$EXECUTE" ]; then RUNKIND="EXECUTE"; else RUNKIND="DRY RUN"; fi
log "$RUNKIND: gate for $ORG/$REPO#$PR at $HEAD_SHA (base $BASE)${PIN:+ (--approve-pin)}, with no owner credential"
# The protection checked is the expected base's (--base); every gate pass refuses a PR whose live base differs.
# Gitea's /branches/ route takes a release line's name with its slash as is.
get "/repos/$ORG/$REPO/branches/$BASE" "$WORK/branch.json" || stop 3 "cannot read the live protection of $BASE"
VERDICT=$(py "$WORK/gate.py" drift "$CONTEXTS" "$BASE" "$WORK/branch.json") || VERDICT="REFUSE the drift check failed"
case $VERDICT in OK\ *) log "protection: ${VERDICT#OK }" ;; *) stop 3 "${VERDICT#REFUSE }" ;; esac
hold_or_stop

# The dry run: one gate pass and the plan. Nothing below this block runs without --execute.
if [ -z "$EXECUTE" ]; then
  gate "$MODE"
  if [ "$BASE" = main ]; then
    merge_plan="mint an owner token, merge $HEAD_SHA (plain merge; force_merge only after Gitea's \"Changed protected files\" refusal), delete the token and prove it answers 401"
  else
    merge_plan="mint an owner token, merge $HEAD_SHA into $BASE (plain merge only; never force_merge into a release line: a \"Changed protected files\" refusal stops), delete the token and prove it answers 401"
  fi
  case $VERDICT in
    OK\ *)
      log "DRY RUN: the gate passes: ${VERDICT#OK }"
      [ -n "$PIN" ] && log "DRY RUN: owner-ack is already green: no approve-pin needed"
      log "DRY RUN: would merge now: $merge_plan" ;;
    PIN\ *)
      read -r _ RUN _ <<< "$VERDICT"
      log "DRY RUN: the gate passes except owner-ack: ${VERDICT#PIN * * }"
      log "DRY RUN: would mint an owner token, post 'approve-pin $HEAD_SHA', re-run the failed jobs of run $RUN, and delete the token"
      log "DRY RUN: would then wait with no token until every context passes, and merge: $merge_plan" ;;
    START\ *)
      log "DRY RUN: would close and reopen the PR as workstation-bot, once, so that its checks start, and wait for them: ${VERDICT#START }"
      exit 6 ;;
    WAIT\ *)
      log "DRY RUN: would wait (up to $MAX_POLLS polls of ${POLL_SECONDS}s, no credential) for: ${VERDICT#WAIT }"
      exit 6 ;;
    READFAIL\ *) stop 3 "${VERDICT#READFAIL }" ;;
    *) stop 3 "${VERDICT#REFUSE }" ;;
  esac
  log "DRY RUN: nothing minted, posted or merged. Re-run with --execute to do it."
  exit 0
fi

if [ -n "$PIN" ]; then
  wait_gate pin
  if [[ "$VERDICT" == PIN\ * ]]; then
    read -r _ RUN ACK_IDS _ <<< "$VERDICT"
    log "gate passed except owner-ack (run $RUN): ${VERDICT#PIN * * }"
    hold_or_stop " (again, before the approve-pin)"
    mint pin || stop 4 "owner token mint failed"
    printf '{"body":"approve-pin %s"}' "$HEAD_SHA" > "$WORK/pin.json"
    code=$(owner_call POST "/repos/$ORG/$REPO/issues/$PR/comments" "$WORK/pin.json")
    [ "$code" = 201 ] || stop 4 "the approve-pin comment was refused: HTTP $code $(head -c 200 "$WORK/resp")"
    log "approve-pin $HEAD_SHA posted"
    code=$(owner_call POST "/repos/$ORG/$REPO/actions/runs/$RUN/rerun-failed-jobs")
    case $code in 2??) ;; *) stop 4 "the re-run of run $RUN was refused: HTTP $code $(head -c 200 "$WORK/resp")" ;; esac
    log "re-ran the failed jobs of run $RUN -> HTTP $code"
    revoke || exit 5
    wait_gate pin "$ACK_IDS"
  else
    log "owner-ack is already green: no approve-pin needed"
  fi
else
  wait_gate strict
fi
log "gate passed: ${VERDICT#OK }"
hold_or_stop " (again, before the merge)"

# fresh_read WHAT: read the PR again right before a merge POST, since Gitea's merge API takes no expected base. FRESH is
# its live base. Anything but an open PR at FULL_HEAD_SHA with the expected base (and, into a release line, still an
# eligible release PR) stops (exit 4) before the POST; the trap deletes the token. A read with no answer within
# OWNER_MERGE_HELD_READ_SECONDS fails the same way. Nothing was merged at that point: the plain merge has not been
# sent, or answered 405.
FRESH=""
fresh_read() {
  get_held "/repos/$ORG/$REPO/pulls/$PR" "$WORK/fresh.json" \
    || stop 4 "cannot re-read the PR before the $1 ($READ_ERR); nothing merged"
  VERDICT=$(py "$WORK/gate.py" fresh "$CONTEXTS" "$REPO" "$BASE" "$HEAD_SHA" "$WORK/fresh.json") \
    || VERDICT="REFUSE the pre-merge check failed"
  case $VERDICT in
    OK\ *) FRESH=${VERDICT#OK } ;;
    *) stop 4 "re-read before the $1: ${VERDICT#REFUSE }; nothing merged" ;;
  esac
}

mint merge || stop 4 "owner token mint failed"
fresh_read "merge POST"
printf '{"Do":"merge","head_commit_id":"%s"}' "$HEAD_SHA" > "$WORK/merge.json"
code=$(owner_call POST "/repos/$ORG/$REPO/pulls/$PR/merge" "$WORK/merge.json")
log "plain merge -> HTTP $code $(head -c 200 "$WORK/resp")"
if [ "$code" = 405 ] && grep -q 'Changed protected files' "$WORK/resp"; then
  fresh_read "force_merge retry"
  if [ "$FRESH" = main ]; then
    printf '{"Do":"merge","head_commit_id":"%s","force_merge":true}' "$HEAD_SHA" > "$WORK/force.json"
    code=$(owner_call POST "/repos/$ORG/$REPO/pulls/$PR/merge" "$WORK/force.json")
    log "force_merge after Gitea's protected-files refusal -> HTTP $code $(head -c 200 "$WORK/resp")"
  else
    # A release line's protected files are Relay's signing-key list and cosign verifier: no automated bypass.
    log "no force_merge into $FRESH: a release line takes a plain merge only; the protected-files change stops here"
  fi
fi
# unverified WHY: the merge answered 200, but where it landed is not known. Said plainly, whatever the exit code.
unverified() {
  echo "[$(ts)] WARNING: the merge of $ORG/$REPO#$PR SUCCEEDED (HTTP 200), but its destination is UNVERIFIED: $1." \
    "Read the PR now and check that it merged $HEAD_SHA into $BASE." >&2
}
if ! revoke; then
  [ "$code" = 200 ] && unverified "the read-back was skipped, because the token's deletion was not confirmed"
  exit 5
fi
[ "$code" = 200 ] || stop 4 "the merge was refused: HTTP $code"

# The merge POST cannot be bound to the base, so read back where it landed (bounded like the reads before it).
if ! get_held "/repos/$ORG/$REPO/pulls/$PR" "$WORK/pr.json"; then
  unverified "the read-back failed ($READ_ERR)"
  exit 8
fi
VERDICT=$(py "$WORK/gate.py" readback "$CONTEXTS" "$REPO" "$BASE" "$HEAD_SHA" "$WORK/pr.json") \
  || VERDICT="REFUSE the read-back check failed"
case $VERDICT in
  OK\ *) log "MERGED $ORG/$REPO#$PR as ${VERDICT#OK }" ;;
  MISMATCH\ *)
    echo "[$(ts)] MISMATCH: $ORG/$REPO#$PR ${VERDICT#MISMATCH }. The PR changed between the last read and the" \
      "merge POST: inspect that merge now and revert it if it is wrong." >&2
    exit 7 ;;
  *)
    unverified "${VERDICT#REFUSE }"
    exit 8 ;;
esac
