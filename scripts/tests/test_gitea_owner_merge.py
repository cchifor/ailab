"""scripts/gitea-owner-merge.sh: owner-gated merges with a one-shot owner token (auth-hardening plan B8, R13).

Runs the script against fakes on PATH: `git` (the workstation-bot credential that scripts/gitea-api.sh reads),
`curl` (a small Gitea API emulator) and `kubectl` (the in-pod token mint and the psql delete). Every fake logs its
argv, and the emulator and kubectl append to one shared event log, so the tests can prove:
  - the gate (head, both bots' approvals, required and reported status contexts, live protection drift) refuses
    BEFORE any kubectl call, so no owner token is ever minted on those paths;
  - on the happy path exactly one token is minted and deleted, used only between the two, and never in any argv;
  - force_merge is sent only after Gitea's "Changed protected files" refusal, and never into a relay release line;
  - the base is the --base (main, or release/v<major>.<minor> for relay only), whose own protection is read (a
    release line must be protected); the PR is re-read right before each merge POST and read back after it, and
    the fake retargets it at chosen moments and records where each merge POST would land;
  - into a release line: a prepare/vX.Y.<patch> head, and the release context present with status success;
  - the reads made after the mint have a deadline (the fake can stall one), and an unverified merge says so;
  - the delete runs even when the merge call fails, and an unconfirmed revocation is loud;
  - without --execute the script is a dry run: one credential-free gate pass and a plan, nothing else.

SAFETY (2026-10-07 incident: a hand-made "guard" PATH was split at a drive colon and a live run merged a PR):
every run first proves that bash resolves kubectl, curl and git to the fakes, and aborts with FakesNotFirst
otherwise, before the script starts. The environment also breaks the real tools (no kubeconfig, a dead HTTPS
proxy, no system or global git config), in case anything still reached one.
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(REPO, "scripts", "gitea-owner-merge.sh")
BASH = shutil.which("bash")
WS_TOKEN = "f00dfeed" * 5  # the routine workstation-bot credential
HEAD = "8a8daed88aa05197de65bfd2d97af00aa740f250"
OLD = "1111111111111111111111111111111111111111"
MERGE_SHA = "9999999999999999999999999999999999999999"
REQUIRED_PLATFORM = [
    "CI / ci-gate*",
    "E2E Preflight / preflight*",
    "E2E Tests / smoke*",
    "Contract Tests / contract-gate*",
    "S2S Authority Guard / guard*",
]
ACK = "CI / owner-ack (pull_request)"
GATE = "CI / ci-gate (pull_request)"
RELAY_CTX = "Verify / verify (pull_request)"  # scripts/owner-ops/required-contexts-relay.txt
PUBLISH = "Publish Relay release / release (pull_request)"  # scripts/owner-ops/release-contexts-relay.txt
RELEASE = "release/v0.26"
# scripts/owner-ops/required-contexts-ailab.txt: six named checks, and a pattern over every pull-request check
REQUIRED_AILAB = [
    "manifests / kustomize build + kubeconform (pull_request)",
    "rules-lint / promtool check rules (pull_request)",
    "script-tests / script unit tests (pull_request)",
    "s2s-phase4 / S2S Phase 4 probe logic (offline) (pull_request)",
    "edge-runtime / Edge registry, Caddyfile and proxy runtime (pull_request)",
    "workbricks-c1-provision / Workbricks c1 OpenBao provision (pull_request)",
    "* (pull_request)",
]
RUN_URL = "/cchifor/platform/actions/runs/71276/jobs/471671"
# the W8 fleet-pin hold (scripts/fleet_pin_hold.py): states, and a PR that moves one worker pin
ARMED = {"record": "ailab#2191", "state": "armed", "frozen_main": None, "fleet_pin_pr": None, "allow": []}
FROZEN = "f" * 40
ACTIVE = dict(ARMED, state="active", frozen_main=FROZEN)
MERGE_BASE = "7" * 40
BEFORE = "b" * 40  # an ancestor of FROZEN
AFTER = "a" * 40   # built after the frozen point
WORKER = "deploy/components/workers/workflow-worker.yaml"
OLD_DIGEST = "sha256:" + "1" * 64


def worker_pin(digest, sha):
    return f"          image: registry.chifor.me/strive/workflow@{digest} # platform main @ sha-{sha}"


def oci_image(revision, repo="strive/workflow"):
    """A single-arch image on the fake registry.chifor.me whose config carries REVISION as its
    org.opencontainers.image.revision label: (digest, {registry path: body}), every digest the body's sha256."""
    def sha(body):
        return "sha256:" + hashlib.sha256(body.encode()).hexdigest()
    cfg = json.dumps({"config": {"Labels": {"org.opencontainers.image.revision": revision}}})
    man = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json", "layers": [],
                      "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": sha(cfg)}})
    return sha(man), {f"/v2/{repo}/manifests/{sha(man)}": man, f"/v2/{repo}/blobs/{sha(cfg)}": cfg}

FAKE_GIT = textwrap.dedent(f"""\
    #!/usr/bin/env bash
    printf '%s\\n' "$*" >> "$FAKE_DIR/argv.git"
    if [ "$1" = credential ] && [ "$2" = fill ]; then
      cat >/dev/null
      printf 'protocol=https\\nhost=git.chifor.me\\nusername=workstation-bot\\npassword={WS_TOKEN}\\n'
      exit 0
    fi
    exit 1
    """)

# Parses the curl options both scripts use (-o FILE, -w FMT, -X METHOD, --data-binary @FILE, -H @- with the
# header on stdin, the URL), then lets respond.py decide. The header travels to respond.py in the environment,
# never in an argv, so the argv log stays a faithful record of what the script put on curl's command line.
FAKE_CURL = textwrap.dedent("""\
    #!/usr/bin/env bash
    printf '%s\\n' "$*" >> "$FAKE_DIR/argv.curl"
    out=""; wfmt=""; method=GET; data=""; url=""; hdr_stdin=0
    while [ $# -gt 0 ]; do
      case "$1" in
        -o) out=$2; shift 2;;
        -w) wfmt=$2; shift 2;;
        -X) method=$2; shift 2;;
        --data-binary) data=$2; shift 2;;
        -H) [ "$2" = "@-" ] && hdr_stdin=1; shift 2;;
        https://*|http://*) url=$1; shift;;
        *) shift;;
      esac
    done
    hdrs=""
    [ "$hdr_stdin" = 1 ] && hdrs=$(cat)
    body=""
    case "$data" in @*) body=$(cat "${data#@}");; esac
    resp=$(printf '%s' "$body" | FAKE_METHOD="$method" FAKE_URL="$url" FAKE_HEADERS="$hdrs" "$FAKE_PY" "$FAKE_DIR/respond.py" | tr -d '\\r')
    code=${resp%%$'\\n'*}
    case "$resp" in *$'\\n'*) rbody=${resp#*$'\\n'};; *) rbody="";; esac
    case "$code" in EXIT*) echo "curl: (7) Failed to connect" >&2; printf '000'; exit "${code#EXIT}";; esac
    if [ -n "$out" ]; then printf '%s' "$rbody" > "$out"; else printf '%s' "$rbody"; fi
    [ -n "$wfmt" ] && printf '%s' "${wfmt//'%{http_code}'/$code}"
    exit 0
    """)

FAKE_KUBECTL = textwrap.dedent("""\
    #!/usr/bin/env bash
    printf '%s\\n' "$*" >> "$FAKE_DIR/argv.kubectl"
    stdin=""
    case " $* " in *" -i "*) stdin=$(cat);; esac
    printf '%s' "$stdin" | FAKE_ARGS="$*" "$FAKE_PY" "$FAKE_DIR/kube.py"
    """)

STATE_HELPERS = textwrap.dedent("""\
    import json, os, re, sys
    D = os.environ["FAKE_DIR"]
    SC = json.load(open(os.path.join(D, "scenario.json"), encoding="utf-8"))
    SP = os.path.join(D, "state.json")
    ST = json.load(open(SP, encoding="utf-8")) if os.path.exists(SP) else {}
    ST.setdefault("minted", {}); ST.setdefault("revoked", [])
    def save():
        with open(SP, "w", encoding="utf-8") as f:
            json.dump(ST, f)
    def event(s):
        with open(os.path.join(D, "events"), "a", encoding="utf-8") as f:
            f.write(s + "\\n")
    # The PR's live base and head ref. A scenario's "retarget" rules ({"after": TRIGGER, "to": BRANCH} and/or
    # "head_ref": REF) change them after a trigger: "mint" (an owner token minted), "read:N" (the N-th PR read
    # answered), "merge:N" (the N-th merge POST answered).
    def live_base():
        return ST.get("base", (SC["pr"].get("base") or {}).get("ref"))
    def retarget(trigger):
        for rule in SC.get("retarget", []):
            if rule["after"] == trigger:
                if "to" in rule:
                    ST["base"] = rule["to"]
                    event(f"RETARGET {rule['to']} after {trigger}")
                if "head_ref" in rule:
                    ST["head_ref"] = rule["head_ref"]
                    event(f"HEAD-REF {rule['head_ref']} after {trigger}")
    """)

# A minimal Gitea: identity by token, the PR, its reviews, the combined status (paged at limit), the branch,
# and the owner-only writes (comment, rerun-failed-jobs, merge). A revoked owner token answers 401.
RESPOND_PY = STATE_HELPERS + textwrap.dedent("""\
    method = os.environ["FAKE_METHOD"]; url = os.environ["FAKE_URL"]
    m = re.search(r"Authorization: token (\\S+)", os.environ.get("FAKE_HEADERS", ""))
    tok = m.group(1) if m else ""
    body = sys.stdin.read()
    if tok == SC["ws_token"]:
        auth = "ws"
    elif tok in ST["minted"].values():
        auth = "revoked" if tok in ST["revoked"] else "owner"
    else:
        auth = "none"
    full = url.split("/api/v1", 1)[1] if "/api/v1" in url else url
    path, _, query = full.partition("?")
    q = dict(kv.split("=", 1) for kv in query.split("&") if "=" in kv)
    event(f"CALL {auth} {method} {path}" + (f" {body}" if body else ""))
    def reply(code, obj=""):
        save()
        print(code)
        print(obj if isinstance(obj, str) else json.dumps(obj))
        sys.exit(0)
    # registry.chifor.me, read by the fleet-pin hold: anonymous only (a credential or a body is a failure)
    if url.startswith("https://registry.chifor.me/"):
        if auth != "none" or body or method != "GET":
            reply(400, {"message": "the registry read was not an anonymous GET"})
        found = SC.get("registry", {}).get(path[len("https://registry.chifor.me"):])
        if found is None:
            reply(404, {"errors": [{"code": "MANIFEST_UNKNOWN"}]})
        reply(200, found)
    if auth in ("none", "revoked"):
        reply(401, {"message": "invalid token"})
    if path == "/user":
        reply(200, {"login": "workstation-bot", "is_admin": False} if auth == "ws" else {"login": "chifor", "is_admin": True})
    base = "/repos/cchifor/" + SC["repo"]
    n = str(SC["pr"]["number"])
    def page(items):
        p, lim = int(q.get("page", 1)), int(q.get("limit", 50))
        return items[(p - 1) * lim:p * lim]
    if method == "GET" and path == f"{base}/pulls/{n}":
        pr = dict(SC["pr"])
        if "base" in ST:
            pr["base"] = {"ref": ST["base"]}
        if "head_ref" in ST:
            pr["head"] = dict(pr.get("head") or {}, ref=ST["head_ref"])
        pr["state"] = ST.get("state", pr.get("state"))
        if ST.get("merged"):
            pr.update(merged=True, state="closed", merge_commit_sha=SC["merge_sha"], base={"ref": ST["merged_into"]})
        ST["pr_reads"] = ST.get("pr_reads", 0) + 1
        i = ST["pr_reads"]
        retarget(f"read:{i}")
        if i in SC.get("stall_reads", []):  # a forge that never answers this read
            event(f"STALL read:{i}")
            save()
            import time
            time.sleep(600)
        if i in SC.get("fail_reads", []):
            reply(502, {"message": "bad gateway"})
        reply(200, pr)
    if method == "GET" and path == f"{base}/pulls/{n}/reviews":
        reply(200, page(SC["reviews"]))
    # a branch by its name, slash and all, as Gitea's /branches/* route takes it: main is SC["branch"]
    if method == "GET" and path.startswith(f"{base}/branches/"):
        name = path[len(f"{base}/branches/"):]
        found = SC.get("branches", {}).get(name, SC["branch"] if name == "main" else None)
        if found is None:
            reply(404, {"message": "branch does not exist"})
        reply(200, found)
    # the W8 fleet-pin hold: its state on ailab main (one entry per read, the last repeats), the PR's file list,
    # raw files at a commit ("<ref>:<path>"), and the commits API's sha=X&not=FROZEN ancestry answer
    if method == "GET" and path == "/repos/cchifor/ailab/raw/scripts/owner-ops/w8-fleet-pin-hold.json":
        i = ST.get("hold_reads", 0)
        ST["hold_reads"] = i + 1
        reply(200, SC["holds"][min(i, len(SC["holds"]) - 1)])
    if method == "GET" and path.startswith(f"{base}/git/commits/"):  # who made it; the forge has the commit of an old head too
        reply(200, {"commit": {"author": {"email": SC.get("head_author", "somebody@example.invalid")}}})
    if method == "GET" and path == f"{base}/actions/workflows/relay-agent-plan-review.yaml/runs":
        if q.get("branch") != "main" or "review_runs" not in SC:
            reply(404, {"message": "not found"})
        i = ST["run_reads"] = ST.get("run_reads", 0) + 1
        reply(200, {"workflow_runs": SC["review_runs"][min(i, len(SC["review_runs"])) - 1]})
    if method == "GET" and path == f"{base}/pulls/{n}/files":
        reply(200, page(SC.get("pr_files", [])))
    if method == "GET" and path.startswith(f"{base}/raw/"):
        text = SC.get("raw", {}).get(q.get("ref", "") + ":" + path[len(base) + 5:])
        if text is None:
            reply(404, {"message": "not found"})
        reply(200, text)
    if method == "GET" and path == f"{base}/commits":
        reply(200, [] if q.get("sha") in SC.get("ancestors", []) else [{"sha": q.get("sha")}])
    if method == "GET" and path.startswith(f"{base}/commits/") and path.endswith("/status"):
        if q.get("page", "1") == "1" and ST.get("status_fails", 0) < SC.get("status_fail_reads", 0):
            ST["status_fails"] = ST.get("status_fails", 0) + 1
            reply(502, {"message": "bad gateway"})
        phases, key = (SC["after_rerun"], "reads_after") if ST.get("rerun") else (SC["statuses"], "reads")
        if ST.get("reopened"):  # somebody else's event started the checks of a workflow's pull request
            phases, key = SC["after_reopen"], "reads_reopened"
        idx = min(ST.get(key, 0), len(phases) - 1)
        items = page(phases[idx])
        if q.get("page", "1") == "1":
            ST[key] = ST.get(key, 0) + 1
        reply(200, {"state": "x", "statuses": items, "total_count": len(items)})
    if method == "PATCH" and auth == "ws" and path == f"{base}/pulls/{n}":
        want = json.loads(body)["state"]
        for kind in ("", ":302", ":stall"):  # refused, sent elsewhere, never answered; nothing is changed
            if want + kind in SC.get("state_fails", []):
                SC["state_fails"].remove(want + kind)
                json.dump(SC, open(os.path.join(D, "scenario.json"), "w", encoding="utf-8"))
                if kind == ":stall":
                    save()
                    import time
                    time.sleep(600)
                reply(302 if kind else 500, {"message": "no"})
        ST["reopened"] = want == "open" and ST.get("state") == "closed"
        ST["state"] = want
        reply(201, {})
    if method == "POST" and auth == "owner":
        if path == f"{base}/issues/{n}/comments":
            reply(201, {"id": 1})
        if re.fullmatch(base + r"/actions/runs/\\d+/rerun-failed-jobs", path):
            ST["rerun"] = True
            reply(201, {})
        if path == f"{base}/pulls/{n}/merge":
            i = ST.get("merges", 0)
            ST["merges"] = i + 1
            code, obj = SC["merge_responses"][min(i, len(SC["merge_responses"]) - 1)]
            event(f"MERGE-POST {i + 1} into {live_base()} -> {code}")  # where Gitea would merge it, at the POST
            if code == 200 and not SC.get("merge_not_recorded"):  # merge_not_recorded: 200, but the PR reads open
                ST["merged"] = True
                ST["merged_into"] = live_base()
            retarget(f"merge:{i + 1}")
            reply(code, obj)
    reply(404 if auth == "owner" else 403, {"message": "not here"})
    """)

KUBE_PY = STATE_HELPERS + textwrap.dedent("""\
    args = os.environ["FAKE_ARGS"]
    stdin = sys.stdin.read()
    if " get pod" in " " + args:
        if "cnpg.io/cluster=infra-pg" in args:
            print("pod/infra-pg-6")
        elif "app.kubernetes.io/name=gitea" in args:
            print("pod/gitea-86f5679868-586wg")
        sys.exit(0)
    if "generate-access-token" in args:
        name = re.search(r"--token-name (\\S+)", args).group(1)
        event(f"MINT {name}")
        if SC.get("mint_fail"):
            print("Command error: boom", file=sys.stderr)
            sys.exit(1)
        tok = ("c0ffee%02d" % (len(ST["minted"]) + 1)).ljust(40, "e")
        ST["minted"][name] = tok
        retarget("mint")
        save()
        print(tok)
        sys.exit(0)
    if "psql" in args:
        if stdin.lower().startswith("delete"):
            name = re.search(r"and name='([^']+)'", stdin).group(1)
            event(f"DELETE {name}")
            if not SC.get("revocation_ineffective") and name in ST["minted"]:
                ST["revoked"].append(ST["minted"][name])
            save()
            if SC.get("term_on_delete"):
                # an impatient operator or task runner: TERM to the script while it deletes the token
                import subprocess
                subprocess.run(["pkill", "-TERM", "-f", "gitea-owner-merge.sh %s %s" % (SC["repo"], SC["pr"]["number"])])
            print("DELETE 1")
        elif "string_agg" in stdin:
            event("LIST")
            live = [k for k, v in ST["minted"].items() if v not in ST["revoked"]]
            print(",".join(["cc-admin-20260913"] + live))
        sys.exit(0)
    sys.exit(1)
    """)


def status(context, state, sid, url=None):
    return {"id": sid, "context": context, "status": state,
            "target_url": url or "/cchifor/platform/actions/runs/71276/jobs/471600"}


def green(**overrides):
    """A fully green platform head: the five required contexts, owner-ack, and a skipped job."""
    ctx = {
        GATE: "success",
        "E2E Preflight / preflight (pull_request)": "success",
        "E2E Tests / smoke (pull_request)": "success",
        "Contract Tests / contract-gate (pull_request)": "success",
        "S2S Authority Guard / guard (pull_request)": "success",
        ACK: "success",
        "CI / frontend (pull_request)": "skipped",
    }
    ctx.update(overrides)
    out = []
    for i, (c, s) in enumerate(ctx.items(), start=1):
        if s is not None:
            out.append(status(c, s, 100 + i, RUN_URL if c == ACK else None))
    return out


class FakesNotFirst(RuntimeError):
    """Raised BEFORE the script runs when a real kubectl, curl or git would be used (2026-10-07 incident)."""


def approved(login, commit=HEAD, rid=1, state="APPROVED", dismissed=False):
    return {"id": rid, "user": {"login": login}, "state": state, "commit_id": commit, "dismissed": dismissed}


@unittest.skipIf(BASH is None, "bash not available")
class GiteaOwnerMergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bin = os.path.join(self.tmp, "bin")
        self.dir = os.path.join(self.tmp, "fake")
        os.makedirs(self.bin)
        os.makedirs(self.dir)
        for name, src in (("git", FAKE_GIT), ("curl", FAKE_CURL), ("kubectl", FAKE_KUBECTL)):
            p = os.path.join(self.bin, name)
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(src)
            os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        for name, src in (("respond.py", RESPOND_PY), ("kube.py", KUBE_PY)):
            with open(os.path.join(self.dir, name), "w", encoding="utf-8", newline="\n") as f:
                f.write(src)
        for f in ("argv.git", "argv.curl", "argv.kubectl", "events"):
            open(os.path.join(self.dir, f), "w").close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fresh(self):
        """A clean fake world for the next case of a looping test."""
        self.tearDown()
        self.setUp()

    # -- scenario and run -------------------------------------------------------------------------------------
    def scenario(self, **kw):
        sc = {
            "ws_token": WS_TOKEN,
            "repo": "platform",
            "merge_sha": MERGE_SHA,
            "pr": {"number": 7, "state": "open", "merged": False, "draft": False, "title": "feat: x",
                   "head": {"sha": HEAD}, "base": {"ref": "main"}, "mergeable": True},
            "reviews": [approved("reviewer-claude", rid=1), approved("reviewer-codex", rid=2)],
            "statuses": [green()],
            "after_rerun": [green()],
            "branch": {"name": "main", "protected": True, "enable_status_check": True,
                       "status_check_contexts": list(REQUIRED_PLATFORM)},
            "merge_responses": [[200, ""]],
            "holds": [ARMED],
        }
        sc.update(kw)
        with open(os.path.join(self.dir, "scenario.json"), "w", encoding="utf-8") as f:
            json.dump(sc, f)

    def env(self, polls="2", path_first=True, held=None):
        """The script's environment. The fakes' bin dir goes FIRST on PATH, joined with os.pathsep in the native
        form (Git Bash converts a native Windows PATH; a drive-colon path joined with ':' would be split).
        Second line of defence, should a real tool ever be reached anyway: no kubeconfig, a dead HTTPS proxy,
        and no system or global git config (so no credential helper)."""
        e = dict(os.environ)
        e["PATH"] = (self.bin + os.pathsep + e["PATH"]) if path_first else e["PATH"]
        e["FAKE_DIR"] = self.dir.replace("\\", "/")
        e["FAKE_PY"] = sys.executable.replace("\\", "/")  # CI runners may have python3 only
        e["OWNER_MERGE_POLL_SECONDS"] = "0"
        e["OWNER_MERGE_MAX_POLLS"] = polls
        e.pop("OWNER_MERGE_HELD_READ_SECONDS", None)
        if held:
            e["OWNER_MERGE_HELD_READ_SECONDS"] = held
        e["KUBECONFIG"] = os.path.join(self.tmp, "no-such-kubeconfig")
        for proxy in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            e[proxy] = "http://127.0.0.1:9"
        e.pop("NO_PROXY", None)
        e.pop("no_proxy", None)
        e["GIT_CONFIG_NOSYSTEM"] = "1"
        e["GIT_CONFIG_GLOBAL"] = os.path.join(self.tmp, "no-such-gitconfig")
        return e

    def resolved_tools(self, env, prelude=""):
        """Where bash resolves kubectl, curl and git under ENV (after the shell PRELUDE), as native paths."""
        probe = prelude + ('for t in kubectl curl git; do p=$(command -v "$t") || p="<none>"; '
                 'if command -v cygpath >/dev/null 2>&1 && [ "$p" != "<none>" ]; then p=$(cygpath -m "$p"); fi; '
                 'echo "$t=$p"; done')
        out = subprocess.run([BASH, "-c", probe], capture_output=True, text=True, env=env, timeout=30).stdout
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    def assert_fakes_first(self, env, prelude=""):
        """Abort unless every tool the script can reach the forge or the cluster with is a fake."""
        want = os.path.normcase(os.path.normpath(self.bin))
        tools = self.resolved_tools(env, prelude)
        for t in ("kubectl", "curl", "git"):
            got = tools.get(t, "<none>")
            if got == "<none>" or os.path.normcase(os.path.normpath(os.path.dirname(got))) != want:
                raise FakesNotFirst(f"{t} resolves to {got}, not the fake in {self.bin}: refusing to run the script")

    def run_script(self, *args, polls="2", execute=True, held=None):
        e = self.env(polls, held=held)
        self.assert_fakes_first(e)
        argv = [*args, "--execute"] if execute else list(args)
        return subprocess.run([BASH, SCRIPT, *argv], capture_output=True, text=True, env=e, timeout=300)

    # -- log readers -----------------------------------------------------------------------------------------
    def read(self, name):
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return [line for line in f.read().splitlines() if line]

    def events(self):
        return self.read("events")

    def mints(self):
        return [e for e in self.events() if e.startswith("MINT ")]

    def deletes(self):
        return [e for e in self.events() if e.startswith("DELETE ")]

    def owner_calls(self):
        return [e for e in self.events() if e.startswith("CALL owner ")]

    def merge_bodies(self):
        return [json.loads(e.split(" ", 4)[4]) for e in self.owner_calls() if e.split(" ")[3].endswith("/merge")]

    def minted_tokens(self):
        p = os.path.join(self.dir, "state.json")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return list(json.load(f)["minted"].values())

    def assert_no_secret_in_argv_or_output(self, r):
        secrets = [WS_TOKEN] + self.minted_tokens()
        for log in ("argv.git", "argv.curl", "argv.kubectl"):
            for line in self.read(log):
                for s in secrets:
                    self.assertNotIn(s, line, log)
        for s in secrets:
            self.assertNotIn(s, r.stdout + r.stderr)

    def assert_refused_without_minting(self, r):
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.read("argv.kubectl"), [], "kubectl must not run before the gate passes")
        self.assertEqual(self.mints(), [])
        self.assertEqual(self.owner_calls(), [])

    # -- the harness guard (2026-10-07: a hand-built PATH let a "read-only" run reach the real tools) -----------
    def test_harness_resolves_every_tool_to_the_fakes(self):
        tools = self.resolved_tools(self.env())
        for t in ("kubectl", "curl", "git"):
            self.assertEqual(os.path.normcase(os.path.normpath(os.path.dirname(tools[t]))),
                             os.path.normcase(os.path.normpath(self.bin)), (t, tools))

    def test_harness_guard_aborts_when_the_fakes_are_not_first(self):
        with self.assertRaises(FakesNotFirst):
            self.assert_fakes_first(self.env(path_first=False))
        if os.name == "nt":
            # the incident's exact mistake, inside bash: a drive-colon dir prepended to the POSIX PATH with ':'
            # is split into "C" and "/Users/...", so the real tools win
            prelude = 'PATH="%s:$PATH"; ' % self.bin.replace("\\", "/")
            with self.assertRaises(FakesNotFirst):
                self.assert_fakes_first(self.env(path_first=False), prelude)

    # -- dry run is the default: no mint, comment, re-run or merge without --execute ---------------------------
    def assert_nothing_but_reads(self):
        self.assertEqual(self.read("argv.kubectl"), [], "a dry run never calls kubectl")
        self.assertEqual(self.mints(), [])
        self.assertEqual(self.owner_calls(), [])
        calls = [e for e in self.events() if e.startswith("CALL ")]
        self.assertTrue(calls and all(e.startswith(("CALL ws GET ", "CALL none GET https://registry.chifor.me/v2/"))
                                      for e in calls), calls)

    def test_without_execute_it_is_a_dry_run(self):
        self.scenario(merge_responses=[[405, {"message": "Changed protected files"}], [200, ""]])
        r = self.run_script("platform", "7", HEAD, execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DRY RUN", r.stdout)
        self.assertIn("would merge", r.stdout)
        self.assert_nothing_but_reads()

    def test_explicit_dry_run_flag_is_the_same(self):
        self.scenario()
        r = self.run_script("platform", "7", HEAD, "--dry-run", execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DRY RUN", r.stdout)
        self.assert_nothing_but_reads()

    def test_dry_run_with_approve_pin_names_the_pin_and_the_run(self):
        self.scenario(statuses=[green(**{ACK: "failure", GATE: "failure"})])
        r = self.run_script("platform", "7", HEAD, "--approve-pin", execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"approve-pin {HEAD}", r.stdout)
        self.assertIn("run 71276", r.stdout)
        self.assert_nothing_but_reads()

    def test_dry_run_refuses_like_the_real_run(self):
        self.scenario(statuses=[green(**{"E2E Tests / smoke (pull_request)": "failure"})])
        r = self.run_script("platform", "7", HEAD, execute=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assert_nothing_but_reads()

    def test_dry_run_does_not_wait_for_pending_checks(self):
        self.scenario(statuses=[green(**{GATE: "pending"})])
        r = self.run_script("platform", "7", HEAD, polls="5", execute=False)
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertIn("would wait", r.stdout)
        pr_reads = [e for e in self.events() if e == "CALL ws GET /repos/cchifor/platform/pulls/7"]
        self.assertEqual(len(pr_reads), 1, "one gate pass, no polling")
        self.assert_nothing_but_reads()

    # -- argument and file checks ----------------------------------------------------------------------------
    def test_bad_arguments_exit_2_without_any_call(self):
        self.scenario()
        for args in (("platform", "7", HEAD[:12]), ("platform", "x7", HEAD), ("platform", "7", HEAD.upper()),
                     ("../platform", "7", HEAD), ("platform", "7", HEAD, "--force"), ("platform", "7"),
                     ("platform", "7", HEAD, "--dry-run"), ("platform", "7", HEAD, "extra")):
            r = self.run_script(*args)  # each with --execute appended: --dry-run plus --execute is refused
            self.assertEqual(r.returncode, 2, args)
        self.assertEqual(self.read("argv.curl"), [])
        self.assertEqual(self.read("argv.kubectl"), [])

    def test_repo_without_a_contexts_file_is_refused(self):
        self.scenario(repo="nosuchrepo")
        r = self.run_script("nosuchrepo", "7", HEAD)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("required-contexts-nosuchrepo.txt", r.stdout + r.stderr)
        self.assertEqual(self.read("argv.curl"), [])
        self.assertEqual(self.read("argv.kubectl"), [])

    def test_shipped_context_files_are_lf_and_match_the_live_lists(self):
        d = os.path.join(REPO, "scripts", "owner-ops")
        # workbricks: GET /branches/main on 2026-11-27 (enable_status_check, one required context).
        # home: the rule scripts/owner-ops/reviewer-onboard-check.ops applies (2026-12-20).
        # tracerig: the rule scripts/owner-ops/reviewer-onboard.ops applies (2026-12-30).
        # ailab: the rule scripts/owner-ops/ailab-main-merge-rule.ops applies (owner decision 2026-12-26).
        # relay: GET /branches/main and /branches/release/v0.26 on 2026-12-21 (the same one context; the file covers both).
        # release-contexts-relay: the release workflow's context as relay#1010's head reported it on 2026-12-21.
        expected = {"required-contexts-platform": REQUIRED_PLATFORM, "required-contexts-ailab": REQUIRED_AILAB,
                    "required-contexts-workbricks": ["CI / verify (pull_request)"],
                    "required-contexts-home": ["CI / check (pull_request)"], "required-contexts-relay": [RELAY_CTX],
                    "required-contexts-tracerig": ["CI / verify (pull_request)"],
                    "release-contexts-relay": [PUBLISH]}
        for repo, want in expected.items():
            with open(os.path.join(d, f"{repo}.txt"), "rb") as f:
                raw = f.read()
            self.assertNotIn(b"\r", raw, repo)
            patterns = [l for l in raw.decode("utf-8").splitlines() if l.strip() and not l.startswith("#")]
            self.assertEqual(patterns, want, repo)

    # -- the gate refuses before minting ---------------------------------------------------------------------
    def test_refuses_when_the_head_moved(self):
        self.scenario(pr={"number": 7, "state": "open", "merged": False, "draft": False, "title": "feat: x",
                          "head": {"sha": OLD}, "base": {"ref": "main"}})
        r = self.run_script("platform", "7", HEAD)
        self.assert_refused_without_minting(r)
        self.assertIn("head moved", r.stdout + r.stderr)

    def test_refuses_an_already_merged_or_closed_pr(self):
        for pr in ({"state": "closed", "merged": True}, {"state": "closed", "merged": False}):
            self.fresh()
            base = {"number": 7, "draft": False, "title": "feat: x", "head": {"sha": HEAD}, "base": {"ref": "main"}}
            base.update(pr)
            self.scenario(pr=base)
            r = self.run_script("platform", "7", HEAD)
            self.assert_refused_without_minting(r)

    def test_refuses_a_wip_or_draft_pr(self):
        # Gitea's own prefixes (WIP:, [WIP]) set draft; the gate also refuses any title that starts with the
        # word WIP (reviewer-codex on ailab#1136): an owner gate errs on the side of refusing.
        for extra in ({"title": "WIP: feat: x"}, {"title": "[WIP] feat"}, {"draft": True}, {"title": "WIP feature"},
                      {"title": "WIP - feature"}, {"title": "wip: x"}, {"title": "(WIP) x"}, {"title": " [ wip ] x"}):
            self.fresh()
            pr = {"number": 7, "state": "open", "merged": False, "draft": False, "title": "feat: x",
                  "head": {"sha": HEAD}, "base": {"ref": "main"}}
            pr.update(extra)
            self.scenario(pr=pr)
            r = self.run_script("platform", "7", HEAD)
            self.assert_refused_without_minting(r)

    def test_a_title_that_only_starts_with_wip_letters_is_not_wip(self):
        pr = {"number": 7, "state": "open", "merged": False, "draft": False, "title": "Wipe stale tokens",
              "head": {"sha": HEAD}, "base": {"ref": "main"}}
        self.scenario(pr=pr)
        r = self.run_script("platform", "7", HEAD, execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_refuses_when_a_bot_did_not_approve_the_head(self):
        cases = [
            [approved("reviewer-claude", rid=1)],  # codex never reviewed
            [approved("reviewer-claude", rid=1), approved("reviewer-codex", commit=OLD, rid=2)],  # stale head
            [approved("reviewer-claude", rid=1), approved("reviewer-codex", rid=2),
             approved("reviewer-codex", rid=3, state="REQUEST_CHANGES")],  # latest at head is not an approval
            [approved("reviewer-claude", rid=1), approved("reviewer-codex", rid=2, dismissed=True)],
            [approved("reviewer-claude", rid=1), approved("someone-else", rid=2)],
        ]
        for reviews in cases:
            self.fresh()
            self.scenario(reviews=reviews)
            r = self.run_script("platform", "7", HEAD)
            self.assert_refused_without_minting(r)

    def test_reads_every_page_of_reviews(self):
        # 60 unrelated reviews first: an approval on page 2 must be found (and the gate must pass).
        noise = [approved("someone-else", rid=i, state="COMMENT") for i in range(1, 61)]
        self.scenario(reviews=noise + [approved("reviewer-claude", rid=61), approved("reviewer-codex", rid=62)])
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_refuses_when_a_required_context_failed(self):
        self.scenario(statuses=[green(**{"E2E Tests / smoke (pull_request)": "failure"})])
        r = self.run_script("platform", "7", HEAD)
        self.assert_refused_without_minting(r)
        self.assertIn("E2E Tests / smoke", r.stdout + r.stderr)

    def test_refuses_when_a_required_context_stays_pending(self):
        self.scenario(statuses=[green(**{"S2S Authority Guard / guard (pull_request)": "pending"})])
        r = self.run_script("platform", "7", HEAD, polls="3")
        self.assert_refused_without_minting(r)

    def test_refuses_when_a_required_context_is_missing(self):
        self.scenario(statuses=[green(**{"E2E Preflight / preflight (pull_request)": None})])
        r = self.run_script("platform", "7", HEAD)
        self.assert_refused_without_minting(r)
        self.assertIn("E2E Preflight / preflight*", r.stdout + r.stderr)

    def test_refuses_when_any_reported_context_failed(self):
        # force_merge bypasses every check, so a failed context that is not required still refuses.
        self.scenario(statuses=[green(**{"CI / frontend (pull_request)": "failure"})])
        r = self.run_script("platform", "7", HEAD)
        self.assert_refused_without_minting(r)

    def test_refuses_when_owner_ack_failed_without_approve_pin(self):
        self.scenario(statuses=[green(**{ACK: "failure", GATE: "failure"})])
        r = self.run_script("platform", "7", HEAD)
        self.assert_refused_without_minting(r)
        self.assertIn("--approve-pin", r.stdout + r.stderr)

    def test_refuses_when_live_protection_requires_a_context_the_file_lacks(self):
        self.scenario(branch={"name": "main", "enable_status_check": True,
                              "status_check_contexts": REQUIRED_PLATFORM + ["New Gate / new*"]})
        r = self.run_script("platform", "7", HEAD)
        self.assert_refused_without_minting(r)
        self.assertIn("New Gate / new*", r.stdout + r.stderr)

    def test_reads_every_page_of_the_combined_status(self):
        # 120 skipped contexts first: the required ones sit on page 3 and must still be found.
        filler = [status(f"CI / job{i} (pull_request)", "skipped", 1000 + i) for i in range(120)]
        self.scenario(statuses=[filler + green()])
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_waits_without_a_credential_then_mints_once_green(self):
        pending = green(**{GATE: "pending", "E2E Tests / smoke (pull_request)": "pending"})
        self.scenario(statuses=[pending, pending, green()])
        r = self.run_script("platform", "7", HEAD, polls="5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ev = self.events()
        first_mint = next(i for i, e in enumerate(ev) if e.startswith("MINT "))
        status_reads = [i for i, e in enumerate(ev) if e.startswith("CALL ws GET") and e.endswith("/status")]
        self.assertGreaterEqual(len(status_reads), 3)
        self.assertTrue(all(i < first_mint for i in status_reads), "every status read happens before the mint")
        self.assertEqual(len(self.mints()), 1)

    # -- a pull request that a workflow opened: its checks start with the event of a real account -----------------
    WORKFLOW_PR = {"number": 7, "state": "open", "merged": False, "draft": False, "title": "chore: approve a plan",
                   "head": {"sha": HEAD}, "base": {"ref": "main"}, "mergeable": True, "user": {"login": "gitea-actions"}}
    OWN_STATUS = [status("relay-agent-automation / checks run before this commit was proposed", "success", 90)]

    def workflow_scenario(self, **kw):
        self.scenario(**{"pr": self.WORKFLOW_PR, "statuses": [self.OWN_STATUS],
                         "after_reopen": [self.OWN_STATUS, green(**{GATE: "pending"}), green()], **kw})

    def state_calls(self):
        return [json.loads(e.split(" ", 4)[4])["state"] for e in self.events() if e.startswith("CALL ws PATCH ")]

    def test_the_checks_of_a_workflows_pull_request_are_started_once_and_waited_for(self):
        self.workflow_scenario()
        r = self.run_script("platform", "7", HEAD, polls="6")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state_calls(), ["closed", "open"], "once, though the next read still shows no check")
        ev = self.events()
        self.assertLess(max(i for i, e in enumerate(ev) if e.startswith("CALL ws PATCH ")),
                        next(i for i, e in enumerate(ev) if e.startswith("MINT ")), "with no owner token")
        self.assertFalse([e for e in ev if "/statuses/" in e], "no status is posted: a posted one proves nothing")
        self.assertEqual(len(self.merge_bodies()), 1)
        self.assert_no_secret_in_argv_or_output(r)

    def test_a_started_check_that_fails_or_never_reports_refuses(self):
        for after in ([green(**{GATE: "failure"})], [self.OWN_STATUS]):
            with self.subTest(after=after[0][0]):
                self.fresh()
                self.workflow_scenario(after_reopen=after)
                r = self.run_script("platform", "7", HEAD, polls="3")
                self.assert_refused_without_minting(r)
                self.assertEqual(self.state_calls(), ["closed", "open"])

    def test_a_dry_run_says_that_the_checks_would_be_started_and_changes_nothing(self):
        self.workflow_scenario()
        r = self.run_script("platform", "7", HEAD, execute=False)
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertIn("would close and reopen the PR as workstation-bot", r.stdout)
        self.assert_nothing_but_reads()

    def test_the_checks_of_a_workflows_commit_on_a_persons_pull_request_are_started(self):
        """A push with a job's token starts nothing, whoever opened the pull request."""
        self.workflow_scenario(pr=dict(self.WORKFLOW_PR, user={"login": "workstation-bot"}), statuses=[[]],
                               head_author="relay-agent-automation@noreply.invalid")
        r = self.run_script("platform", "7", HEAD, polls="6")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state_calls(), ["closed", "open"])

    # -- an approval of a plan: only while the plan review says that this plan still waits ------------------------
    def approval_scenario(self, *reads, ref="relay-agent/approve-relay-agent-sdn", repo="ailab"):
        """READS: for each read of the runs, the runs the forge answers with, as (minutes ago, conclusion or None)."""
        with open(os.path.join(REPO, "scripts", "owner-ops", f"required-contexts-{repo}.txt"), encoding="utf-8") as f:
            contexts = [line.strip() for line in f if line.strip() and not line.startswith("#")]
        ago = lambda minutes: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60 * minutes))  # noqa: E731
        self.scenario(
            repo=repo, pr=dict(self.WORKFLOW_PR, head={"sha": HEAD, "ref": ref}),
            branch={"name": "main", "protected": True, "enable_status_check": True, "status_check_contexts": contexts},
            statuses=[[status(c.replace("*", "x"), "success", 200 + i) for i, c in enumerate(contexts)]
                      + [status("any / check (pull_request)", "success", 199)]],
            review_runs=[[{"id": 900 - i, "status": "completed" if end else "in_progress", "conclusion": end or "", "started_at": ago(m)}
                          for i, (m, end) in enumerate(runs)] for runs in reads])

    def test_an_approval_is_merged_only_after_a_fresh_plan_review(self):
        for label, runs, said in (("old", [(21, "success"), (36, "success")], "started 21 minutes ago"), ("never", [], "has never run on main"),
                                  ("red", [(3, "failure"), (18, "success")], "is failure, not success"),
                                  ("running", [(1, None), (16, "success")], "is in_progress, not success")):
            with self.subTest(label):
                self.fresh()
                self.approval_scenario(runs)
                r = self.run_script("ailab", "7", HEAD)
                self.assert_refused_without_minting(r)
                self.assertIn(said, r.stdout + r.stderr)
                r = self.run_script("ailab", "7", HEAD, execute=False)
                self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.fresh()
        self.approval_scenario([(19, "success"), (34, "failure")])
        r = self.run_script("ailab", "7", HEAD)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_an_approval_waits_for_the_next_plan_review(self):
        self.approval_scenario([(25, "success")], [(1, None), (25, "success")], [(1, "success"), (25, "success")])
        r = self.run_script("ailab", "7", HEAD, polls="5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sum(e.endswith("/actions/workflows/relay-agent-plan-review.yaml/runs") for e in self.events()), 3)

    def test_no_other_pull_request_asks_for_the_plan_review(self):
        for ref, repo in (("relay-agent/clear-relay-agent-sdn", "ailab"), ("feat/x", "ailab"), ("relay-agent/approve-x", "relay")):
            with self.subTest(ref=ref, repo=repo):
                self.fresh()
                self.approval_scenario([(500, "failure")], ref=ref, repo=repo)
                r = self.run_script(repo, "7", HEAD)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertFalse([e for e in self.events() if "/actions/workflows/" in e])

    def test_nothing_is_reopened_when_a_person_opened_it_or_a_check_has_started_or_a_bot_has_not_approved(self):
        person = dict(self.WORKFLOW_PR, user={"login": "workstation-bot"})
        for label, kw in (("a person's", {"pr": person}), ("started", {"statuses": [green(**{GATE: "pending"})]}),
                          ("not approved", {"reviews": [approved("reviewer-claude")]})):
            with self.subTest(label):
                self.fresh()
                self.workflow_scenario(**kw)
                self.assert_refused_without_minting(self.run_script("platform", "7", HEAD))
                self.assertEqual(self.state_calls(), [])

    def test_a_pull_request_that_was_closed_for_its_checks_is_opened_again(self):
        for fails, calls, said in ((["open"], ["closed", "open", "open"], ""), (["closed"], ["closed", "open"], "could not be started"),
                                   # An answer that is none is not believed: the PR is read back.
                                   (["open:302", "open:stall"], ["closed"] + ["open"] * 3, ""),
                                   (["open"] * 3, ["closed"] + ["open"] * 3, "Look for a newer PR of the same branch"),
                                   (["open", "open:302", "open:302"], ["closed"] + ["open"] * 3, "THE PR IS CLOSED and could not be reopened")):
            with self.subTest(fails=fails):
                self.fresh()
                self.workflow_scenario(state_fails=fails)
                r = self.run_script("platform", "7", HEAD, polls="6", held="3")
                self.assertEqual(self.state_calls(), calls, r.stdout + r.stderr)
                self.assertIn(said, r.stderr)
                if said:
                    self.assert_refused_without_minting(r)
                else:
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    # -- the owner operation --------------------------------------------------------------------------------
    def test_happy_path_mints_once_merges_and_deletes_once(self):
        self.scenario()
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1)
        self.assertEqual(self.mints()[0][5:], self.deletes()[0][7:], "the minted token is the one deleted")
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD}])
        self.assertIn(MERGE_SHA, r.stdout)
        self.assertIn("HTTP 401", r.stdout)  # the post-revocation proof
        self.assertIn("cc-admin-20260913", r.stdout)  # the remaining chifor tokens are listed
        self.assert_no_secret_in_argv_or_output(r)

    def test_token_is_used_only_between_mint_and_delete(self):
        self.scenario()
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ev = self.events()
        i_mint = next(i for i, e in enumerate(ev) if e.startswith("MINT "))
        i_del = next(i for i, e in enumerate(ev) if e.startswith("DELETE "))
        self.assertLess(i_mint, i_del)
        between = ev[i_mint + 1:i_del]
        # owner calls, plus the credential-free re-read of the PR right before the merge POST
        reread = ("CALL ws GET /user", "CALL ws GET /repos/cchifor/platform/pulls/7")
        self.assertTrue(between and all(e.startswith(("CALL owner ", "MERGE-POST ")) or e in reread for e in between),
                        between)
        self.assertIn(reread[1], between)
        merge_post = next(e for e in between if e.startswith("CALL owner POST /repos/cchifor/platform/pulls/7/merge"))
        self.assertLess(between.index(reread[1]), between.index(merge_post))
        # after the delete, the token answers 401 (the revoked call) and is never used again for real
        self.assertTrue(all(not e.startswith("CALL owner ") for e in ev[i_del:]))
        self.assertTrue(any(e.startswith("CALL revoked GET /user") for e in ev[i_del:]))

    def test_curl_reads_no_config_and_follows_no_redirects(self):
        self.scenario()
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for argv in self.read("argv.curl"):
            self.assertTrue(argv.startswith("-q "), argv)
            self.assertIn("--proto =https", argv)
            self.assertIn("--max-redirs 0", argv)
            self.assertIn("https://git.chifor.me/api/v1/", argv)

    def test_force_merge_only_after_changed_protected_files(self):
        self.scenario(merge_responses=[[405, {"message": "Changed protected files", "url": "x"}], [200, ""]])
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD},
                                               {"Do": "merge", "head_commit_id": HEAD, "force_merge": True}])
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1)
        self.assert_no_secret_in_argv_or_output(r)

    def test_no_force_merge_after_any_other_refusal_and_the_token_is_deleted(self):
        self.scenario(merge_responses=[[405, {"message": "Not all required status checks successful"}]])
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD}])
        self.assertEqual(len(self.deletes()), 1)
        self.assertIn("HTTP 401", r.stdout + r.stderr)

    def test_delete_runs_when_the_merge_call_fails_in_transport(self):
        self.scenario(merge_responses=[["EXIT7", ""]])
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1)
        self.assert_no_secret_in_argv_or_output(r)

    def test_delete_runs_when_the_mint_returns_garbage(self):
        self.scenario(mint_fail=True)
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1, "a half-made token is deleted by name")
        self.assertEqual(self.owner_calls(), [])

    @unittest.skipIf(os.name == "nt" or shutil.which("pkill") is None, "POSIX signals and pkill needed")
    def test_signals_during_the_revocation_do_not_abort_it(self):
        # reviewer-claude on ailab#1136: a TERM during the delete runs the exit trap, and a SECOND one during the
        # trap's own delete must not abort it. A unique PR number keeps pkill's pattern on this run only.
        self.scenario(term_on_delete=True,
                      pr={"number": 424242, "state": "open", "merged": False, "draft": False, "title": "feat: x",
                          "head": {"sha": HEAD}, "base": {"ref": "main"}})
        r = self.run_script("platform", "424242", HEAD)
        ev = self.events()
        self.assertGreaterEqual(len(self.deletes()), 1)
        last_delete = max(i for i, e in enumerate(ev) if e.startswith("DELETE "))
        self.assertIn("LIST", ev[last_delete:], (r.returncode, r.stdout, r.stderr))
        self.assertIn("next use -> HTTP 401", r.stdout, r.stderr)
        self.assertNotIn("NOT CONFIRMED", r.stdout + r.stderr)

    def test_a_transient_read_failure_while_waiting_is_retried(self):
        self.scenario(status_fail_reads=1)
        r = self.run_script("platform", "7", HEAD, polls="3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.mints()), 1)

    def test_persistent_read_failures_refuse_without_minting(self):
        self.scenario(status_fail_reads=99)
        r = self.run_script("platform", "7", HEAD, polls="10")
        self.assert_refused_without_minting(r)
        self.assertIn("read", r.stdout + r.stderr)

    def test_unconfirmed_revocation_is_loud(self):
        self.scenario(revocation_ineffective=True)
        r = self.run_script("platform", "7", HEAD)
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("NOT CONFIRMED", r.stdout + r.stderr)
        self.assert_no_secret_in_argv_or_output(r)

    # -- --approve-pin ---------------------------------------------------------------------------------------
    def pin_scenario(self, after=None, **kw):
        failed = green(**{ACK: "failure", GATE: "failure"})
        rerun_pending = [s for s in green(**{ACK: "pending", GATE: "pending"})]
        for s in rerun_pending:
            if s["context"] in (ACK, GATE):
                s["id"] += 500  # the rerun posts NEW statuses
        done = green()
        for s in done:
            if s["context"] in (ACK, GATE):
                s["id"] += 600
        self.scenario(statuses=[failed],
                      after_rerun=after if after is not None else [failed, rerun_pending, done], **kw)

    def test_approve_pin_posts_the_full_head_reruns_and_merges_with_two_short_tokens(self):
        self.pin_scenario()
        r = self.run_script("platform", "7", HEAD, "--approve-pin", polls="6")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        owner = self.owner_calls()
        self.assertIn(f'CALL owner POST /repos/cchifor/platform/issues/7/comments {{"body":"approve-pin {HEAD}"}}',
                      owner)
        self.assertIn("CALL owner POST /repos/cchifor/platform/actions/runs/71276/rerun-failed-jobs", owner)
        self.assertEqual(len(self.mints()), 2)
        self.assertEqual(len(self.deletes()), 2)
        # never hold a token across the wait: the first token is deleted before the post-pin status polls,
        # and the second is minted only after them
        ev = self.events()
        d1 = next(i for i, e in enumerate(ev) if e.startswith("DELETE "))
        m2 = [i for i, e in enumerate(ev) if e.startswith("MINT ")][1]
        polls = [i for i, e in enumerate(ev[d1:m2]) if e.startswith("CALL ws GET") and e.endswith("/status")]
        self.assertGreaterEqual(len(polls), 3)
        self.assertFalse([e for e in ev[d1:m2] if e.startswith("CALL owner ")])
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD}])
        self.assert_no_secret_in_argv_or_output(r)

    def test_approve_pin_refuses_when_another_context_failed(self):
        self.scenario(statuses=[green(**{ACK: "failure", GATE: "failure",
                                         "Contract Tests / contract-gate (pull_request)": "failure"})])
        r = self.run_script("platform", "7", HEAD, "--approve-pin")
        self.assert_refused_without_minting(r)

    def test_approve_pin_stops_when_owner_ack_fails_again_after_the_rerun(self):
        again = green(**{ACK: "failure", GATE: "failure"})
        for s in again:
            if s["context"] in (ACK, GATE):
                s["id"] += 700  # a NEW failure, not the one the pin was posted for
        self.pin_scenario(after=[again])
        r = self.run_script("platform", "7", HEAD, "--approve-pin", polls="4")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(len(self.mints()), 1, "no merge token after a failed acknowledgement")
        self.assertEqual(len(self.deletes()), 1)
        self.assertEqual(self.merge_bodies(), [])

    def test_approve_pin_skips_the_pin_when_owner_ack_is_already_green(self):
        self.scenario()
        r = self.run_script("platform", "7", HEAD, "--approve-pin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.mints()), 1)
        self.assertFalse([e for e in self.owner_calls() if "/comments" in e or "rerun" in e])

    def test_approve_pin_refuses_a_head_without_owner_ack(self):
        self.scenario(statuses=[green(**{ACK: None})])
        r = self.run_script("platform", "7", HEAD, "--approve-pin")
        self.assert_refused_without_minting(r)

    # -- the W8 fleet-pin hold (ailab#2191; scripts/fleet_pin_hold.py has the rule's own tests) ----------------
    def hold_kw(self, to_sha, holds, built_from=None):
        """Scenario parts for a platform PR that moves the workflow worker pin to an image whose provenance comment
        says TO_SHA and whose revision label is BUILT_FROM (default: the same commit)."""
        digest, registry = oci_image(built_from or to_sha)
        base = "spec:\n" + worker_pin(OLD_DIGEST, "0" * 40) + "\n"
        return {
            "holds": holds,
            "pr": {"number": 7, "state": "open", "merged": False, "draft": False, "title": "deploy: pin",
                   "head": {"sha": HEAD}, "base": {"ref": "main"}, "merge_base": MERGE_BASE, "changed_files": 1},
            "pr_files": [{"filename": WORKER, "status": "changed",
                          "raw_url": f"https://git.chifor.me/cchifor/platform/raw/commit/{HEAD}/{WORKER}"}],
            "raw": {f"{MERGE_BASE}:{WORKER}": base,
                    f"{HEAD}:{WORKER}": base.replace(worker_pin(OLD_DIGEST, "0" * 40), worker_pin(digest, to_sha))},
            "ancestors": [BEFORE],
            "registry": registry,
        }

    def registry_calls(self):
        return [e for e in self.events() if "registry.chifor.me" in e]

    def hold_reads(self):
        return [e for e in self.events() if "w8-fleet-pin-hold.json" in e]

    def test_hold_armed_logs_one_line_per_check_and_changes_nothing(self):
        self.pin_scenario(**self.hold_kw(AFTER, [ARMED]))
        r = self.run_script("platform", "7", HEAD, "--approve-pin", polls="6")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("fleet-pin hold: ailab#2191 is armed: no hold on fleet pins", r.stdout)
        # read at the start, before the approve-pin and before the merge; nothing else is read for the hold
        self.assertEqual(len(self.hold_reads()), 3)
        self.assertFalse([e for e in self.events()
                          if e.endswith(("/pulls/7/files", "/commits")) or "/platform/raw/" in e])
        self.assertEqual(self.registry_calls(), [])
        self.assertEqual(len(self.mints()), 2)
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD}])

    def test_hold_active_refuses_a_pin_after_the_frozen_point_in_the_dry_run(self):
        self.scenario(statuses=[green(**{ACK: "failure", GATE: "failure"})], **self.hold_kw(AFTER, [ACTIVE]))
        r = self.run_script("platform", "7", HEAD, "--approve-pin", execute=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(f"{WORKER}:2 sha-{AFTER} is not frozen_main or an ancestor of it", r.stderr)
        self.assertIn("reviewed ailab PR", r.stderr)
        self.assertNotIn("would mint", r.stdout)
        self.assert_nothing_but_reads()

    def test_hold_active_refuses_before_any_mint_in_every_mode(self):
        for args, statuses in ((("--approve-pin",), [green(**{ACK: "failure", GATE: "failure"})]),
                               ((), [green()])):  # owner-ack already green (acknowledged by someone else)
            self.fresh()
            self.scenario(statuses=statuses, **self.hold_kw(AFTER, [ACTIVE]))
            r = self.run_script("platform", "7", HEAD, *args)
            self.assert_refused_without_minting(r)
            self.assertIn(f"sha-{AFTER}", r.stderr)

    def test_hold_active_passes_a_pin_from_before_the_frozen_point(self):
        self.pin_scenario(**self.hold_kw(BEFORE, [ACTIVE]))
        r = self.run_script("platform", "7", HEAD, "--approve-pin", polls="6")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 changed fleet pin line(s), none held (1 before the frozen point; every digest's "
                      "org.opencontainers.image.revision is its provenance)", r.stdout)
        self.assertEqual(len(self.mints()), 2)
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD}])
        self.assert_no_secret_in_argv_or_output(r)

    def test_hold_active_reads_the_registry_anonymously_and_refuses_a_digest_its_provenance_does_not_name(self):
        # the comment names an ancestor of the frozen point, the image was built after it
        self.scenario(statuses=[green(**{ACK: "failure", GATE: "failure"})],
                      **self.hold_kw(BEFORE, [ACTIVE], built_from=AFTER))
        r = self.run_script("platform", "7", HEAD, "--approve-pin", execute=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(f"has org.opencontainers.image.revision={AFTER}, not the provenance sha-{BEFORE}", r.stderr)
        calls = self.registry_calls()
        self.assertEqual(len(calls), 2, calls)  # the manifest, then its config
        self.assertTrue(all(e.startswith("CALL none GET https://registry.chifor.me/v2/strive/workflow/") for e in calls))
        reg_argv = [a for a in self.read("argv.curl") if "registry.chifor.me" in a]
        self.assertEqual(len(reg_argv), 2)
        for argv in reg_argv:
            self.assertTrue(argv.startswith("-q "), argv)
            self.assertIn("--proto =https", argv)
            self.assertIn("--max-redirs 0", argv)
            self.assertNotIn("Authorization", argv)
            self.assertNotIn("@-", argv, "no header is read from stdin: nothing to send")
        self.assert_nothing_but_reads()

    def test_hold_active_refuses_when_the_registry_cannot_confirm_the_digest(self):
        self.scenario(statuses=[green(**{ACK: "failure", GATE: "failure"})],
                      **dict(self.hold_kw(BEFORE, [ACTIVE]), registry={}))
        r = self.run_script("platform", "7", HEAD, "--approve-pin", execute=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("registry.chifor.me did not serve strive/workflow manifests/", r.stderr)
        self.assertIn("(HTTP 404)", r.stderr)

    def test_hold_active_refuses_an_added_tag_plus_digest_without_provenance(self):
        # reviewer-codex on #2193: `:latest@sha256:` used to read as "changes no fleet pin line"
        kw = self.hold_kw(BEFORE, [ACTIVE])
        digest = next(p.rsplit("/", 1)[1] for p in kw["registry"] if "/manifests/" in p)
        kw["raw"][f"{HEAD}:{WORKER}"] = (kw["raw"][f"{MERGE_BASE}:{WORKER}"]
                                         + f"          image: registry.chifor.me/strive/workflow:latest@{digest}\n")
        self.scenario(statuses=[green(**{ACK: "failure", GATE: "failure"})], **kw)
        r = self.run_script("platform", "7", HEAD, "--approve-pin", execute=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(f"{WORKER}:3 has no `# platform main @ sha-<40 hex>` provenance", r.stderr)
        self.assert_nothing_but_reads()

    def test_hold_active_refuses_a_digest_turned_into_a_tag(self):
        kw = self.hold_kw(BEFORE, [ACTIVE])
        kw["raw"][f"{HEAD}:{WORKER}"] = "spec:\n          image: registry.chifor.me/strive/workflow:latest\n"
        self.scenario(statuses=[green(**{ACK: "failure", GATE: "failure"})], **kw)
        r = self.run_script("platform", "7", HEAD, "--approve-pin", execute=False)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(f"{WORKER}:2 names the platform image registry.chifor.me/strive/workflow:latest without a "
                      "digest", r.stderr)
        self.assertEqual(self.registry_calls(), [])

    def test_hold_activated_during_the_wait_stops_before_the_merge(self):
        # armed at the start and before the approve-pin, active by the time the merge is due
        self.pin_scenario(**self.hold_kw(AFTER, [ARMED, ARMED, ACTIVE]))
        r = self.run_script("platform", "7", HEAD, "--approve-pin", polls="6")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("fleet-pin hold (again, before the merge)", r.stderr)
        self.assertEqual(len(self.mints()), 1, "the pin token only; no merge token")
        self.assertEqual(len(self.deletes()), 1)
        self.assertEqual(self.merge_bodies(), [])

    def test_home_needs_only_its_contexts_file(self):
        # cchifor/home (2026-12-20) needs no special handling beyond its contexts file (only platform has some: the
        # fleet-pin hold). Green with that one context: the dry run would merge. Without it: it would wait.
        home_rule = {"name": "main", "protected": True, "enable_status_check": True,
                     "status_check_contexts": ["CI / check (pull_request)"]}
        self.scenario(repo="home", branch=home_rule, statuses=[[status("CI / check (pull_request)", "success", 101)]])
        r = self.run_script("home", "7", HEAD, execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("would merge", r.stdout)
        self.assert_nothing_but_reads()
        self.assertEqual(self.hold_reads(), [])
        self.fresh()
        self.scenario(repo="home", branch=home_rule, statuses=[[status("CI / verify (pull_request)", "success", 101)]])
        r = self.run_script("home", "7", HEAD, execute=False)
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assert_nothing_but_reads()

    @staticmethod
    def ailab_statuses(**overrides):
        """A green cchifor/ailab head: the named checks every pull request runs. OVERRIDES: workflow name (with _ for
        -) -> state, or None for a check that never reported."""
        states = {c: "success" for c in REQUIRED_AILAB if not c.startswith("*")}
        for c in states:
            states[c] = overrides.pop(c.split(" / ")[0].replace("-", "_"), states[c])
        states.update({f"{w.replace('_', '-')} / {w.replace('_', '-')} (pull_request)": s for w, s in overrides.items()})
        return [status(c, s, 100 + i) for i, (c, s) in enumerate(states.items()) if s is not None]

    def test_ailab_needs_its_named_checks_and_every_other_pull_request_check_green(self):
        rule = {"name": "main", "protected": True, "enable_status_check": True,
                "status_check_contexts": list(REQUIRED_AILAB)}
        for label, statuses, code in (
                ("green", self.ailab_statuses(), 0),
                ("a path-filtered check that ran and passed", self.ailab_statuses(runner_scripts="success"), 0),
                ("a path-filtered check that Gitea reports as skipped", self.ailab_statuses(runner_scripts="skipped"), 0),
                ("a path-filtered check still running", self.ailab_statuses(runner_scripts="pending"), 6),
                ("a path-filtered check that failed", self.ailab_statuses(runner_scripts="failure"), 3),
                ("a named check that never reported", self.ailab_statuses(script_tests=None), 6),
                ("a named check that failed", self.ailab_statuses(manifests="failure"), 3),
                # one of the three suites split out of manifests (#3071), named since 2027-01-02
                ("a split-out check that never reported", self.ailab_statuses(s2s_phase4=None), 6),
                ("a split-out check that failed", self.ailab_statuses(workbricks_c1_provision="failure"), 3),
                # a pull request that a job opened: Gitea starts no workflow for it, and the job's own status is no substitute
                ("only the status a job posted about itself",
                 [status("relay-agent-automation / checks run before this commit was proposed", "success", 100)], 6)):
            with self.subTest(label):
                self.fresh()
                self.scenario(repo="ailab", branch=rule, statuses=[statuses])
                r = self.run_script("ailab", "7", HEAD, execute=False)
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertIn(f"protection: main requires {len(REQUIRED_AILAB)} context(s), all in the contexts file",
                              r.stdout)
                self.assert_nothing_but_reads()

    def test_hold_is_not_read_for_other_repositories(self):
        self.scenario(repo="ailab", branch={"name": "main", "enable_status_check": False},
                      statuses=[self.ailab_statuses()], holds=[ACTIVE])
        r = self.run_script("ailab", "7", HEAD, execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.hold_reads(), [])
        self.assertNotIn("fleet-pin hold", r.stdout + r.stderr)

    # -- relay release lines (relay#1010): --base release/v<major>.<minor>, for relay only ----------------------
    def relay_scenario(self, base=RELEASE, release_contexts=(RELAY_CTX,), main_contexts=(RELAY_CTX,), **kw):
        """A green relay release PR (prepare/v0.26.2 -> BASE); both branches protected, requiring the given contexts."""
        def rule(name, contexts):
            return {"name": name, "protected": True, "enable_status_check": True,
                    "status_check_contexts": list(contexts)}
        sc = {
            "repo": "relay",
            "pr": {"number": 7, "state": "open", "merged": False, "draft": False, "title": "chore(release): v0.26.2",
                   "head": {"sha": HEAD, "ref": "prepare/v0.26.2"}, "base": {"ref": base}, "mergeable": True},
            "branch": rule("main", main_contexts),
            "branches": {RELEASE: rule(RELEASE, release_contexts)},
            "statuses": [[status(RELAY_CTX, "success", 101), status(PUBLISH, "success", 102)]],
        }
        sc.update(kw)
        self.scenario(**sc)

    def branch_reads(self):
        return [e.split(" ", 3)[3] for e in self.events() if e.startswith("CALL ws GET ") and "/branches/" in e]

    def test_relay_release_base_passes_and_its_own_protection_is_read(self):
        # main's protection requires a context the file lacks: reading it instead of the release line's would refuse
        self.relay_scenario(main_contexts=(RELAY_CTX, "Main Only / x*"))
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE, execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"(base {RELEASE})", r.stdout)
        self.assertIn(f"protection: {RELEASE} requires 1 context(s), all in the contexts file", r.stdout)
        self.assertIn(f"release: {PUBLISH}=success", r.stdout)
        self.assertIn(f"would merge now: mint an owner token, merge {HEAD} into {RELEASE} (plain merge only; never "
                      "force_merge into a release line", r.stdout)
        self.assertEqual(self.branch_reads(), [f"/repos/cchifor/relay/branches/{RELEASE}"], "never main's protection")
        self.assert_nothing_but_reads()
        self.assertEqual(self.hold_reads(), [])

    def test_relay_release_base_refuses_when_its_protection_requires_a_context_the_file_lacks(self):
        # main's protection is fine here; the release line's is not, and it is the one that counts
        self.relay_scenario(release_contexts=(RELAY_CTX, "Release / sign-check*"))
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assert_refused_without_minting(r)
        self.assertIn(f"the live protection of {RELEASE} requires context(s) the contexts file lacks: "
                      "Release / sign-check*", r.stderr)
        self.assertEqual(self.branch_reads(), [f"/repos/cchifor/relay/branches/{RELEASE}"])

    def test_relay_release_base_refuses_when_the_protection_answers_for_another_branch(self):
        self.relay_scenario(branches={RELEASE: {"name": "main", "protected": True, "enable_status_check": True,
                                                "status_check_contexts": [RELAY_CTX]}})
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assert_refused_without_minting(r)
        self.assertIn(f"the protection read for {RELEASE} answered for main", r.stderr)

    def test_relay_release_base_refuses_when_the_release_line_does_not_exist(self):
        self.relay_scenario(branches={})
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assert_refused_without_minting(r)
        self.assertIn(f"cannot read the live protection of {RELEASE}", r.stderr)

    def test_relay_release_base_must_be_a_protected_branch(self):
        # scripts/relay-image-sign.py signs only a merge into a branch that reads protected: true
        for rule, shown in (({"name": RELEASE, "protected": False, "enable_status_check": False}, "False"),
                            ({"name": RELEASE, "enable_status_check": True,
                              "status_check_contexts": [RELAY_CTX]}, "None")):
            for execute in (False, True):
                self.fresh()
                self.relay_scenario(branches={RELEASE: rule})
                r = self.run_script("relay", "7", HEAD, "--base", RELEASE, execute=execute)
                self.assert_refused_without_minting(r)
                self.assertIn(f"{RELEASE} is not a protected branch (protected={shown})", r.stderr)
                self.assertNotIn("CALL ws GET /repos/cchifor/relay/pulls/7", self.events(), "refused before the gate")

    def test_bad_base_arguments_exit_2_without_any_call(self):
        cases = (("relay", "release/foo"), ("relay", "develop"), ("relay", "release/v0.26.2"), ("relay", "release/v1"),
                 ("relay", "Release/v0.26"), ("relay", "release/v0.26\n"), ("relay", ""), ("ailab", RELEASE),
                 ("platform", RELEASE))
        for repo, base in cases:
            self.fresh()
            self.relay_scenario(repo=repo)
            r = self.run_script(repo, "7", HEAD, "--base", base)
            self.assertEqual(r.returncode, 2, (repo, base, r.stdout + r.stderr))
            self.assertIn("--base must be main, or for relay a release line", r.stderr)
        for args in (("--base",), ("--base", RELEASE, "--base", RELEASE), (f"--base={RELEASE}",)):
            self.fresh()
            self.relay_scenario()
            r = self.run_script("relay", "7", HEAD, *args, execute=False)
            self.assertEqual(r.returncode, 2, (args, r.stdout + r.stderr))
        self.assertEqual(self.read("argv.curl"), [])
        self.assertEqual(self.read("argv.kubectl"), [])

    def test_relay_base_other_than_main_or_a_release_line_is_refused(self):
        for base in ("release/foo", "release/v0.26.2", "release/v1", "release/v0.x", "Release/v0.26", "release/v0.26-rc1",
                     "release/v0.26/x", "release/v0.26\n", "prepare/v0.26.2", "develop", None):
            self.fresh()
            self.relay_scenario(base=base)
            r = self.run_script("relay", "7", HEAD)
            self.assert_refused_without_minting(r)
            self.assertIn(f"the PR targets {base}", r.stderr)
            self.assertIn("not main or release/v<major>.<minor>", r.stderr)

    def test_release_base_is_refused_for_every_other_repository(self):
        for repo in ("ailab", "platform"):
            self.fresh()
            self.relay_scenario(repo=repo, main_contexts=())
            r = self.run_script(repo, "7", HEAD)
            self.assert_refused_without_minting(r)
            self.assertIn(f"the PR targets {RELEASE}, not main: a release/v<major>.<minor> base is allowed for relay "
                          f"only, not {repo}", r.stderr)
        # and any other non-main base reads as before
        self.fresh()
        self.relay_scenario(repo="ailab", base="develop", main_contexts=())
        r = self.run_script("ailab", "7", HEAD)
        self.assert_refused_without_minting(r)
        self.assertIn("the PR targets develop, not main", r.stderr)
        self.assertNotIn("release/v<major>", r.stderr)

    def test_a_live_base_other_than_the_expected_one_is_refused_in_both_modes(self):
        # a dry run and an --execute run with the same arguments judge the same base
        for pr_base, args, expected in ((RELEASE, (), "main"), ("main", ("--base", RELEASE), RELEASE)):
            for execute in (False, True):
                self.fresh()
                self.relay_scenario(base=pr_base)
                r = self.run_script("relay", "7", HEAD, *args, execute=execute)
                self.assert_refused_without_minting(r)
                self.assertIn(f"the PR targets {pr_base}, not the expected base {expected} (give --base {pr_base} if "
                              "that is the target)", r.stderr)
                self.assertEqual(self.branch_reads(), [f"/repos/cchifor/relay/branches/{expected}"])

    def test_main_base_is_unchanged(self):
        # a PR into main needs no prepare/ head ref and no release context
        for repo, contexts, statuses in (("relay", (RELAY_CTX,), [status(RELAY_CTX, "success", 101)]),
                                         ("ailab", (), self.ailab_statuses())):
            self.fresh()
            self.relay_scenario(repo=repo, base="main", main_contexts=contexts,
                                pr={"number": 7, "state": "open", "merged": False, "draft": False, "title": "feat: x",
                                    "head": {"sha": HEAD, "ref": "feat/x"}, "base": {"ref": "main"}},
                                statuses=[statuses])
            r = self.run_script(repo, "7", HEAD, execute=False)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("(base main)", r.stdout)
            self.assertNotIn("release:", r.stdout)
            self.assertIn(f"protection: main requires {len(contexts)} context(s), all in the contexts file", r.stdout)
            self.assertIn(f"would merge now: mint an owner token, merge {HEAD} (plain merge; force_merge only after "
                          "Gitea's \"Changed protected files\" refusal)", r.stdout)
            self.assertEqual(self.branch_reads(), [f"/repos/cchifor/{repo}/branches/main"])
            self.assert_nothing_but_reads()

    # -- the release context (scripts/owner-ops/release-contexts-relay.txt): PRESENT and success ----------------
    def test_release_context_absent_waits_then_refuses_at_the_budget(self):
        self.relay_scenario(statuses=[[status(RELAY_CTX, "success", 101)]])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE, execute=False)
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertIn(f"release: {PUBLISH}=missing", r.stdout)
        self.assertIn(f"missing: {PUBLISH}", r.stdout)
        self.assert_nothing_but_reads()
        self.fresh()
        self.relay_scenario(statuses=[[status(RELAY_CTX, "success", 101)]])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE, polls="3")
        self.assert_refused_without_minting(r)
        self.assertIn("not green after 3 polls", r.stderr)
        self.assertIn(f"missing: {PUBLISH}", r.stderr)
        self.assertEqual(len([e for e in self.events() if e == "CALL ws GET /repos/cchifor/relay/pulls/7"]), 3)

    def test_release_context_pending_waits(self):
        self.relay_scenario(statuses=[[status(RELAY_CTX, "success", 101), status(PUBLISH, "pending", 102)]])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE, execute=False)
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertIn(f"release: {PUBLISH}=pending", r.stdout)

    def test_release_context_skipped_failed_or_errored_refuses(self):
        for state in ("skipped", "failure", "error"):
            self.fresh()
            self.relay_scenario(statuses=[[status(RELAY_CTX, "success", 101), status(PUBLISH, state, 102)]])
            r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
            self.assert_refused_without_minting(r)
            self.assertIn(f"a release needs its release context(s) to have succeeded at the head: {PUBLISH}={state}",
                          r.stderr)

    def test_release_context_success_passes(self):
        self.relay_scenario(statuses=[[status(RELAY_CTX, "success", 101), status(PUBLISH, "pending", 102)],
                                      [status(RELAY_CTX, "success", 101), status(PUBLISH, "success", 103)]])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE, polls="3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"release: {PUBLISH}=success", r.stdout)
        self.assertEqual(self.merge_posts(), [f"MERGE-POST 1 into {RELEASE} -> 200"])

    def test_a_release_line_without_a_release_contexts_file_is_refused(self):
        os.makedirs(os.path.join(self.tmp, "repo", "scripts", "owner-ops"))
        for name in ("gitea-owner-merge.sh", "gitea-api.sh"):
            shutil.copy(os.path.join(REPO, "scripts", name), os.path.join(self.tmp, "repo", "scripts", name))
        shutil.copy(os.path.join(REPO, "scripts", "owner-ops", "required-contexts-relay.txt"),
                    os.path.join(self.tmp, "repo", "scripts", "owner-ops", "required-contexts-relay.txt"))
        self.relay_scenario()
        e = self.env()
        self.assert_fakes_first(e)
        r = subprocess.run([BASH, os.path.join(self.tmp, "repo", "scripts", "gitea-owner-merge.sh"), "relay", "7", HEAD,
                            "--base", RELEASE], capture_output=True, text=True, env=e, timeout=300)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("release-contexts-relay.txt", r.stderr)
        self.assertEqual(self.read("argv.curl"), [])

    # -- release PR eligibility: a prepare/vX.Y.<patch> head for release/vX.Y ------------------------------------
    def release_pr(self, head_ref):
        return {"number": 7, "state": "open", "merged": False, "draft": False, "title": "chore(release): x",
                "head": {"sha": HEAD, "ref": head_ref}, "base": {"ref": RELEASE}}

    def test_a_release_pr_must_come_from_the_lines_prepare_branch(self):
        refs = ("feat/backport-x", "prepare/v0.27.1", "prepare/v1.26.2", "prepare/v0.26", "prepare/v0.26.2-rc1",
                "prepare/v0.26.x", "Prepare/v0.26.2", "release/v0.26", None)
        for i, head_ref in enumerate(refs):
            self.fresh()
            self.relay_scenario(pr=self.release_pr(head_ref))
            r = self.run_script("relay", "7", HEAD, "--base", RELEASE, execute=i % 2 == 0)  # both modes, alternately
            self.assert_refused_without_minting(r)
            self.assertIn(f"a release PR into {RELEASE} comes from prepare/v0.26.<patch>, not from {head_ref}", r.stderr)

    def test_any_patch_of_the_lines_prepare_branch_is_eligible(self):
        for head_ref in ("prepare/v0.26.0", "prepare/v0.26.2", "prepare/v0.26.17"):
            self.fresh()
            self.relay_scenario(pr=self.release_pr(head_ref))
            r = self.run_script("relay", "7", HEAD, "--base", RELEASE, execute=False)
            self.assertEqual(r.returncode, 0, (head_ref, r.stdout + r.stderr))

    def test_the_re_read_before_the_merge_post_checks_eligibility_too(self):
        # Gitea does not let a PR change its head branch; the fake does, to prove the re-read checks it anyway
        self.relay_scenario(retarget=[{"after": "mint", "head_ref": "feat/other"}])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn(f"re-read before the merge POST: a release PR into {RELEASE} comes from prepare/v0.26.<patch>, "
                      "not from feat/other; nothing merged", r.stderr)
        self.assertEqual(self.merge_posts(), [])
        self.assertEqual(len(self.deletes()), 1, "the token is deleted")
        self.assertIn("next use -> HTTP 401", r.stdout)

    def test_release_base_still_needs_both_bots_at_the_head(self):
        self.relay_scenario(reviews=[approved("reviewer-claude", rid=1), approved("reviewer-codex", commit=OLD, rid=2)])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assert_refused_without_minting(r)
        self.assertIn("both bots must approve the head", r.stderr)

    def merge_posts(self):
        return [e for e in self.events() if e.startswith("MERGE-POST ")]

    def test_release_base_merges_with_a_plain_merge_commit(self):
        self.relay_scenario()
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD}])
        self.assertEqual(self.merge_posts(), [f"MERGE-POST 1 into {RELEASE} -> 200"])
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1)
        self.assertIn(f"MERGED cchifor/relay#7 as {MERGE_SHA}", r.stdout)
        self.assert_no_secret_in_argv_or_output(r)

    def test_release_base_never_force_merges(self):
        self.relay_scenario(merge_responses=[[405, {"message": "Changed protected files", "url": "x"}], [200, ""]])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD}], "no force_merge call")
        self.assertIn(f"no force_merge into {RELEASE}", r.stdout)
        self.assertIn("the merge was refused: HTTP 405", r.stderr)
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1)
        self.assertIn("next use -> HTTP 401", r.stdout)
        self.assert_no_secret_in_argv_or_output(r)

    # -- retargeting: Gitea's merge API takes no expected base, so the script re-reads and reads back ------------
    def test_a_retarget_during_the_wait_is_refused_before_any_mint(self):
        pending = [status(RELAY_CTX, "pending", 101)]
        self.relay_scenario(statuses=[pending, [status(RELAY_CTX, "success", 102)]],
                            retarget=[{"after": "read:1", "to": "main"}])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE, polls="4")
        self.assert_refused_without_minting(r)
        self.assertIn(f"the PR targets main, not the expected base {RELEASE}", r.stderr)

    def test_a_retarget_after_the_final_gate_read_stops_before_the_merge_post(self):
        # the fake retargets the PR the moment the owner token is minted: after every gate read, before the POST
        for pr_base, args, to in ((RELEASE, ("--base", RELEASE), "main"), ("main", (), RELEASE)):
            self.fresh()
            self.relay_scenario(base=pr_base, retarget=[{"after": "mint", "to": to}])
            r = self.run_script("relay", "7", HEAD, *args)
            self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
            self.assertIn(f"re-read before the merge POST: the PR targets {to}, not the expected base {pr_base}", r.stderr)
            self.assertIn("nothing merged", r.stderr)
            self.assertEqual(self.merge_bodies(), [])
            self.assertEqual(self.merge_posts(), [])
            self.assertEqual(len(self.mints()), 1)
            self.assertEqual(len(self.deletes()), 1, "the token is deleted")
            self.assertIn("next use -> HTTP 401", r.stdout)
            self.assert_no_secret_in_argv_or_output(r)

    def test_a_retarget_between_the_405_and_the_retry_sends_no_force_merge(self):
        # a main PR refused for protected files, then retargeted to a release line before the force_merge retry
        self.relay_scenario(base="main", retarget=[{"after": "merge:1", "to": RELEASE}],
                            merge_responses=[[405, {"message": "Changed protected files", "url": "x"}], [200, ""]])
        r = self.run_script("relay", "7", HEAD)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn(f"re-read before the force_merge retry: the PR targets {RELEASE}, not the expected base main",
                      r.stderr)
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD}], "no force_merge call")
        self.assertEqual(self.merge_posts(), ["MERGE-POST 1 into main -> 405"])
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1, "the token is deleted")
        self.assertIn("next use -> HTTP 401", r.stdout)
        self.assert_no_secret_in_argv_or_output(r)

    def test_force_merge_still_follows_a_fresh_main_read(self):
        self.relay_scenario(base="main",
                            merge_responses=[[405, {"message": "Changed protected files", "url": "x"}], [200, ""]])
        r = self.run_script("relay", "7", HEAD)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.merge_bodies(), [{"Do": "merge", "head_commit_id": HEAD},
                                               {"Do": "merge", "head_commit_id": HEAD, "force_merge": True}])
        self.assertEqual(self.merge_posts(), ["MERGE-POST 1 into main -> 405", "MERGE-POST 2 into main -> 200"])
        ev = self.events()
        reads = [i for i, e in enumerate(ev) if e == "CALL ws GET /repos/cchifor/relay/pulls/7"]
        posts = [i for i, e in enumerate(ev) if e.startswith("MERGE-POST ")]
        self.assertTrue(any(posts[0] < i < posts[1] for i in reads), "a fresh read between the 405 and the retry")

    def test_a_merge_that_reads_back_on_another_base_is_a_loud_mismatch(self):
        # read 1 is the gate pass, read 2 the re-read right before the POST; the retarget lands after it
        self.relay_scenario(retarget=[{"after": "read:2", "to": "main"}])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        ev = self.events()
        order = [next(i for i, e in enumerate(ev) if e.startswith(p)) for p in ("MINT ", "RETARGET ", "MERGE-POST ")]
        self.assertEqual(order, sorted(order), ev)
        self.assertEqual(self.merge_posts(), ["MERGE-POST 1 into main -> 200"])
        self.assertIn(f"MISMATCH: cchifor/relay#7 merged as {MERGE_SHA} into main at head {HEAD}, NOT into the "
                      f"expected {RELEASE} at {HEAD}", r.stderr)
        self.assertNotIn("MERGED cchifor/relay#7", r.stdout)
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1, "the token is deleted")
        self.assertIn("next use -> HTTP 401", r.stdout)
        self.assert_no_secret_in_argv_or_output(r)

    # -- reads after the mint have a deadline; an unverified merge says so ---------------------------------------
    def assert_token_deleted(self, r):
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1, "the token is deleted")
        self.assertEqual(self.mints()[0][5:], self.deletes()[0][7:])
        self.assertIn("next use -> HTTP 401", r.stdout)
        self.assert_no_secret_in_argv_or_output(r)

    def test_a_stalled_re_read_before_the_merge_post_refuses_and_still_revokes(self):
        # read 1 is the gate pass; read 2, the re-read with the token held, never answers
        self.relay_scenario(stall_reads=[2])
        started = time.monotonic()
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE, held="2")
        self.assertLess(time.monotonic() - started, 60, "the deadline, not the stalled read, decides")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("STALL read:2", self.events())
        self.assertIn("cannot re-read the PR before the merge POST (no answer within 2s); nothing merged", r.stderr)
        self.assertEqual(self.merge_posts(), [])
        self.assert_token_deleted(r)

    def test_a_stalled_read_back_is_an_unverified_merge(self):
        # reads: 1 the gate pass, 2 the re-read, 3 the read-back, which never answers
        self.relay_scenario(stall_reads=[3])
        started = time.monotonic()
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE, held="2")
        self.assertLess(time.monotonic() - started, 60)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)
        self.assertEqual(self.merge_posts(), [f"MERGE-POST 1 into {RELEASE} -> 200"])
        self.assertIn("WARNING: the merge of cchifor/relay#7 SUCCEEDED (HTTP 200), but its destination is UNVERIFIED: "
                      "the read-back failed (no answer within 2s)", r.stderr)
        self.assertNotIn("MERGED cchifor/relay#7", r.stdout)
        self.assert_token_deleted(r)

    def test_a_failed_or_inconclusive_read_back_is_an_unverified_merge(self):
        for kw, why in (({"fail_reads": [3]}, "the read-back failed (HTTP 502)"),
                        ({"merge_not_recorded": True}, "the merge answered 200 but the PR does not read as merged")):
            self.fresh()
            self.relay_scenario(**kw)
            r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
            self.assertEqual(r.returncode, 8, r.stdout + r.stderr)
            self.assertIn(f"SUCCEEDED (HTTP 200), but its destination is UNVERIFIED: {why}", r.stderr)
            self.assert_token_deleted(r)

    def test_an_unconfirmed_revocation_after_a_merge_says_it_succeeded_unverified(self):
        self.relay_scenario(revocation_ineffective=True)
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("NOT CONFIRMED", r.stderr)
        self.assertIn("SUCCEEDED (HTTP 200), but its destination is UNVERIFIED: the read-back was skipped, because "
                      "the token's deletion was not confirmed", r.stderr)
        self.assertEqual(len([e for e in self.events() if e == "CALL ws GET /repos/cchifor/relay/pulls/7"]), 2,
                         "no read-back")
        # a refused merge with an unconfirmed revocation claims no merge
        self.fresh()
        self.relay_scenario(revocation_ineffective=True, merge_responses=[[405, {"message": "Not mergeable"}]])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertNotIn("SUCCEEDED", r.stdout + r.stderr)

    def test_execute_needs_a_working_timeout(self):
        # a timeout(1) that cannot run: an --execute run stops before any call; a dry run does not need it
        fake = os.path.join(self.bin, "timeout")
        with open(fake, "w", encoding="utf-8", newline="\n") as f:
            f.write("#!/usr/bin/env bash\necho 'ERROR: Invalid syntax.' >&2\nexit 1\n")
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        self.relay_scenario()
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--execute needs a working timeout(1)", r.stderr)
        self.assertEqual(self.read("argv.curl"), [])
        r = self.run_script("relay", "7", HEAD, "--base", RELEASE, execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
