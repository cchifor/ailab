"""scripts/gitea-owner-op.sh: owner-only Gitea API calls from an ops file, with one one-shot owner token (B8, R13).

Runs the script against fakes on PATH: `curl` (a small Gitea API emulator answering what each scenario says) and
`kubectl` (the pod lookups, the in-pod token mint and the psql delete). Every fake logs its argv, and the emulator
and kubectl append to one shared event log, so the tests can prove:
  - the dry run (the default) validates the ops file and prints the plan, and never calls kubectl or curl;
  - bad input (method, path, placeholders, --var values, the scopes line, body files) exits 2 before any kubectl
    or curl call, so no owner token is ever minted on those paths;
  - --execute mints exactly one token with the scopes the ops file declares, sends each call with the token only
    on curl's stdin, stops at the first unexpected status (exit 4), and deletes the token on every path;
  - an unconfirmed revocation exits 5 and prints the psql delete to run;
  - the token never appears in an argv, stdout or stderr, and no file is left in the cwd or the temp dir;
  - a stdin-secret value reaches the request body exactly, on curl's stdin (a `-K -` config), and is never in an
    argv, an environment, stdout, stderr or any file the script can write: every fake scans the script's temp dir,
    its cwd, the ops dir and (on Linux) every process's cmdline and environ while it runs, also when the caller's
    environment exports the script's variable names or allexport. A bad value, a second stdin-secret line and a
    terminal under --execute are refused before any mint; an echo is scrubbed, and the token is replaced first and
    before the 300-byte cut (on every call); the in-memory response is bounded.

SAFETY (2026-10-07 incident: a hand-made "guard" PATH was split at a drive colon and a live run merged a PR):
every run first proves that bash resolves kubectl and curl to the fakes, and aborts with FakesNotFirst otherwise,
before the script starts. The environment also breaks the real tools (no kubeconfig, a dead HTTPS proxy), in case
anything still reached one. The script is NEVER run against the live forge. (One test runs the REAL curl, without
the script, against a local HTTP server on 127.0.0.1 only, to prove the stdin-secret config line round-trips.)
"""
import hashlib
import http.server
import threading
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(REPO, "scripts", "gitea-owner-op.sh")
PRESETS = os.path.join(REPO, "scripts", "owner-ops")
HOST_TAG = os.path.join(PRESETS, "relay-agent-host-tag.ops")
HOST_TAG_RULE_BACK = os.path.join(PRESETS, "relay-agent-host-tag-protection-rollback.ops")
RENOVATE = os.path.join(PRESETS, "renovate-onboard.ops")
TEMPLATE = os.path.join(PRESETS, "repository-template-settings.ops")
REVIEWER = os.path.join(PRESETS, "reviewer-onboard.ops")
REVIEWER_CHECK = os.path.join(PRESETS, "reviewer-onboard-check.ops")
WB_OUTDATED = os.path.join(PRESETS, "workbricks-main-allow-outdated.ops")
SP_VERIFY_PG = os.path.join(PRESETS, "specpulse-main-require-verify-pg.ops")
AILAB_MERGE = os.path.join(PRESETS, "ailab-main-merge-rule.ops")
AILAB_MERGE_ROLLBACK = os.path.join(PRESETS, "ailab-main-merge-rule-rollback.ops")
RELEASE_READ = os.path.join(PRESETS, "reviewer-release-read.ops")
OLD_REMOVE = os.path.join(PRESETS, "ailab-old-accounts-remove.ops")
OLD_RESTORE = os.path.join(PRESETS, "ailab-old-accounts-restore.ops")
OLD_READOUT = os.path.join(PRESETS, "ailab-old-accounts-readout.sql")
OLD_NINE = ("conductor-bot", "af-reviewer", "agentforge-bootstrap-bot", "agentforge-reviewer-bot", "impl-bot", "ops-bot",
            "planner-bot", "reviewer-bot", "tester-bot")
WB_RELEASE_READER = os.path.join(PRESETS, "workbricks-release-reader.ops")
SECRET_SET = os.path.join(PRESETS, "actions-secret-set.ops")
DSH_REMOVE = os.path.join(PRESETS, "dsh-collaborator-remove.ops")
DSH_READOUT = os.path.join(PRESETS, "dsh-collaborator-readout.sql")
DSH_REPOS = ("ailab", "llm-router", "dsh-team-conductor", "cloudlab", "platform")
DSH_PATHS = [f"/repos/cchifor/{repo}/collaborators/dsh" for repo in DSH_REPOS]
SECRET_ARGS = ("--var", "REPO=workbricks", "--var", "SECRET=REGISTRY_PASSWORD")
SECRET_PATH = "/repos/cchifor/workbricks/actions/secrets/REGISTRY_PASSWORD"
# A FAKE value, never a real one. It holds what could break an encoding: quotes, a backslash, JSON's and HTML's
# specials, non-ASCII, a tab, an inner newline, shell syntax, printf directives and trailing spaces.
FAKE_SECRET = 'fake-secret-value-for-tests "q" back\\slash <&> \u00fcn\u00ef\ttab\nline 2 $(id) `id` %s 100%  '
LEAK = "fake-secret"  # in every encoding of FAKE_SECRET, and in what a cut before the scrub would leave behind
# Part of every token this process's fakes mint. Other tests may run at the same time, and their fakes hold a token in the
# environment by design: the scan of all processes must not take it for this run's. Digits only, so that it holds no "ee".
MARK = f"{secrets.randbelow(10 ** 16):016d}"
FIRST_TOKEN = f"c0ffee01{MARK}".ljust(40, "e")  # the first one the fake kubectl mints
# The bots-only `main` rule, as read from the live protected_branch rows of cchifor/workbricks-apps and cchifor/relay on
# 2026-11-25 (identical but for relay's status context): reviewer-claude=47, reviewer-codex=48, chifor=3.
REVIEWER_PROTECTION = {
    "rule_name": "main",
    "enable_push": False,
    "enable_force_push": False,
    "enable_merge_whitelist": True,
    "merge_whitelist_usernames": ["reviewer-claude", "reviewer-codex", "chifor"],
    "enable_status_check": True,
    "status_check_contexts": ["CI / verify (pull_request)"],
    "required_approvals": 2,
    "enable_approvals_whitelist": True,
    "approvals_whitelist_username": ["reviewer-claude", "reviewer-codex"],
    "block_on_rejected_reviews": True,
    "block_on_official_review_requests": False,
    "block_on_outdated_branch": True,
    "dismiss_stale_approvals": True,
    "ignore_stale_approvals": False,
    "require_signed_commits": False,
    "block_admin_merge_override": False,
}
# The same rule for a repository on repository template v2, whose template-owned CI reports `CI / check
# (pull_request)` (cchifor/home, 2026-12-20). Only the status context differs.
REVIEWER_PROTECTION_CHECK = dict(REVIEWER_PROTECTION, status_check_contexts=["CI / check (pull_request)"])
# cchifor/ailab `main`: who may merge, on which checks, who may push (owner decisions 2026-12-26), and whose approval counts.
# Nothing else of the rule. Gitea ignores a key it does not know, so the names are held here: the last one has no `s`.
AILAB_MERGE_RULE = {
    "enable_merge_whitelist": True,
    "merge_whitelist_usernames": ["reviewer-claude", "reviewer-codex", "chifor"],
    "enable_status_check": True,
    "status_check_contexts": [
        "manifests / kustomize build + kubeconform (pull_request)",
        "rules-lint / promtool check rules (pull_request)",
        "script-tests / script unit tests (pull_request)",
        "s2s-phase4 / S2S Phase 4 probe logic (offline) (pull_request)",
        "edge-runtime / Edge registry, Caddyfile and proxy runtime (pull_request)",
        "workbricks-c1-provision / Workbricks c1 OpenBao provision (pull_request)",
        "* (pull_request)",
    ],
    "enable_push": True,
    "enable_push_whitelist": True,
    "push_whitelist_usernames": ["chifor"],
    "enable_approvals_whitelist": True,
    "approvals_whitelist_username": ["reviewer-claude", "reviewer-codex", "chifor"],
}
# The status that the agent-VM automation (relay#1051) posts about its own change. A copy of CHECK_CONTEXT in
# scripts/relay_agent_forge.py; the test below compares the two as soon as that file is here.
JOBS_OWN_STATUS = "relay-agent-automation / checks run before this commit was proposed"
BASH = shutil.which("bash")
ORIGIN = "https://git.chifor.me/api/v1"
TOKEN_NAME_TAIL = r"-\d{14}-[0-9a-f]{8}"
TEMPLATE_SETTINGS = {
    "template": False,
    "private": False,
    "default_merge_style": "merge",
    "allow_merge_commits": True,
    "allow_rebase": False,
    "allow_rebase_explicit": False,
    "allow_fast_forward_only_merge": False,
    "allow_squash_merge": True,
    "default_delete_branch_after_merge": True,
}

# Parses the curl options the script uses (-o FILE, -w FMT, -X METHOD, --data-binary @FILE, -H @- with the header
# on stdin, -K - with a config on stdin, the URL), then lets respond.py decide. The header travels to respond.py in
# the environment (or, with -K -, inside the config on its stdin), never in an argv, so the argv log stays a
# faithful record of what the script put on curl's command line.
FAKE_CURL = textwrap.dedent("""\
    #!/usr/bin/env bash
    printf '%s\\n' "$*" >> "$FAKE_DIR/argv.curl"
    out=""; wfmt=""; method=GET; data=""; url=""; hdr_stdin=0; cfg_stdin=0; maxtime=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --max-time) maxtime=$2; shift 2;;
        -o) out=$2; shift 2;;
        -w) wfmt=$2; shift 2;;
        -X) method=$2; shift 2;;
        --data-binary) data=$2; shift 2;;
        -H) [ "$2" = "@-" ] && hdr_stdin=1; shift 2;;
        -K) [ "$2" = "-" ] && cfg_stdin=1; shift 2;;
        https://*|http://*) url=$1; shift;;
        *) shift;;
      esac
    done
    if [ "$cfg_stdin" = 1 ]; then
      # the config goes to respond.py as it came: on stdin
      resp=$(FAKE_CONFIG=1 FAKE_METHOD="$method" FAKE_URL="$url" "$FAKE_PY" "$FAKE_DIR/respond.py" | tr -d '\\r')
    else
      hdrs=""
      [ "$hdr_stdin" = 1 ] && hdrs=$(cat)
      body=""
      case "$data" in @*) body=$(cat "${data#@}");; esac
      resp=$(printf '%s' "$body" | FAKE_METHOD="$method" FAKE_URL="$url" FAKE_HEADERS="$hdrs" "$FAKE_PY" "$FAKE_DIR/respond.py" | tr -d '\\r')
    fi
    resp=${resp%x}  # respond.py's sentinel: the body keeps its trailing newlines, as from a real server
    code=${resp%%$'\\n'*}
    case "$resp" in *$'\\n'*) rbody=${resp#*$'\\n'};; *) rbody="";; esac
    case "$code" in EXIT*) echo "curl: (7) Failed to connect" >&2; printf '000'; exit "${code#EXIT}";; esac
    # STALL: a server that accepted the connection and never answers. Real curl gives up at --max-time (exit 28);
    # a call without that bound would hang for ever, so the fake records it and fails loudly instead of hanging.
    if [ "$code" = STALL ]; then
      if [ -z "$maxtime" ]; then echo "UNBOUNDED $method $url" >> "$FAKE_DIR/events"; exit 99; fi
      echo "curl: (28) Operation timed out after ${maxtime}000 milliseconds" >&2; printf '000'; exit 28
    fi
    if [ -n "$out" ]; then printf '%s' "$rbody" > "$out"; else printf '%s' "$rbody"; fi
    # %b: curl's write-out turns \\n into a newline too
    [ -n "$wfmt" ] && printf '%b' "${wfmt//'%{http_code}'/$code}"
    exit 0
    """)

FAKE_KUBECTL = textwrap.dedent("""\
    #!/usr/bin/env bash
    printf '%s\\n' "$*" >> "$FAKE_DIR/argv.kubectl"
    stdin=""
    case " $* " in *" -i "*) stdin=$(cat);; esac
    printf '%s' "$stdin" | FAKE_ARGS="$*" "$FAKE_PY" "$FAKE_DIR/kube.py"
    rc=$?
    # 99: kube.py did its side effects and the call now STALLS (an exec stream that never closes)
    [ "$rc" = 99 ] && exec sleep 60
    exit "$rc"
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
    def scan(tool):
        # While this fake runs (the script is alive and holds the stdin-secret value): look for the needles in every
        # file under the roots the script can write to, and in every process's argv and environment. The fake's own
        # dir (scenario, events, state) is not a root: it holds the value on purpose.
        needles = [n.encode("utf-8") for n in SC.get("needles", [])]
        if not needles:
            return
        files, work, procs = 0, False, 0
        for root in SC.get("scan_roots", []):
            for dirpath, _, filenames in os.walk(root):
                for fn in filenames:
                    p = os.path.join(dirpath, fn)
                    files += 1
                    work = work or fn == "plan.py"
                    try:
                        with open(p, "rb") as f:
                            data = f.read()
                    except OSError:
                        continue
                    if any(n in data for n in needles):
                        event(f"LEAK {tool} file {os.path.relpath(p, root)}")
        if os.path.isdir("/proc"):
            for pid in os.listdir("/proc"):
                # not this fake itself: respond.py gets the token header in its environment by design (FAKE_HEADERS)
                if not pid.isdigit() or pid == str(os.getpid()):
                    continue
                program = "?"
                for what in ("cmdline", "environ"):
                    try:
                        with open(f"/proc/{pid}/{what}", "rb") as f:
                            data = f.read()
                    except OSError:
                        continue
                    procs += 1
                    rows = [r.decode("utf-8", "replace") for r in data.split(bytes(1))]
                    if what == "cmdline":
                        program = " ".join(" ".join(rows).split())[:200]
                    if any(n in data for n in needles):  # say where: the variables' names, and the program
                        names = [r.split("=")[0] for r in rows if any(n.decode("utf-8") in r for n in needles)]
                        event(f"LEAK {tool} proc {pid} {what}: {','.join(names) if what == 'environ' else 'argv'} of {program}")
        event(f"SCAN {tool} files={files} work={'yes' if work else 'no'} procs={procs}")
    """)

# A minimal Gitea: a minted, not revoked owner token is "owner"; anything else answers 401. Each owner call is
# answered from the scenario's responses ("METHOD PATH" -> [code, body]); "ECHO_TOKEN" puts the caller's token in
# the body (to prove the script never prints it), and a code "EXIT7" is a transport failure. The event records
# the request body as a JSON string, so a multi-line body stays on one line.
#
# With FAKE_CONFIG (curl -K -), stdin is a curl config, parsed by curl's rules (tool_parsecfg.c: NAME, then = or :,
# then the value, in double quotes with \\ \" \t \n \r \v escapes). Only ONE header and ONE data-binary line are
# accepted; any other option is refused (BADCONFIG), so the config cannot quietly carry more. "ECHO_SECRET" echoes
# the request's "data" raw and JSON-escaped three ways (ASCII only, UTF-8, and Go's <>& escapes), after SC's
# "echo_prefix".
RESPOND_PY = STATE_HELPERS + textwrap.dedent("""\
    def parse_config(text):
        opts = []
        for line in text.split("\\n"):
            s = line.lstrip(" \\t")
            if not s or s.startswith("#"):
                continue
            m = re.match(r"([A-Za-z0-9-]+)[ \\t]*[=:]?[ \\t]*", s)
            name, rest = m.group(1), s[m.end():]
            if rest.startswith('"'):
                out, i = [], 1
                while i < len(rest) and rest[i] != '"':
                    c = rest[i]
                    if c == "\\\\" and i + 1 < len(rest):
                        i += 1
                        c = {"t": "\\t", "n": "\\n", "r": "\\r", "v": "\\v"}.get(rest[i], rest[i])
                    out.append(c)
                    i += 1
                if i >= len(rest) or rest[i + 1:].strip():
                    opts.append(("BAD-QUOTING", ""))
                    continue
                value = "".join(out)
            else:
                value = rest.split()[0] if rest.split() else ""
            opts.append((name, value))
        return opts
    method = os.environ["FAKE_METHOD"]; url = os.environ["FAKE_URL"]
    bad = ""
    if os.environ.get("FAKE_CONFIG"):
        opts = parse_config(sys.stdin.buffer.read().decode("utf-8"))
        event("CONFIG " + ",".join(n for n, _ in opts))
        names = [n for n, _ in opts]
        if sorted(names) != ["data-binary", "header"]:
            bad = "BADCONFIG " + ",".join(names)
        headers = "\\n".join(v for n, v in opts if n == "header")
        body = "".join(v for n, v in opts if n == "data-binary")
    else:
        headers = os.environ.get("FAKE_HEADERS", "")
        body = sys.stdin.read()
    m = re.search(r"Authorization: token (\\S+)", headers)
    tok = m.group(1) if m else ""
    if tok in ST["minted"].values():
        auth = "revoked" if tok in ST["revoked"] else "owner"
    else:
        auth = "none"
    path = url.split("/api/v1", 1)[1] if "/api/v1" in url else url
    event(f"CALL {auth} {method} {path}" + (" " + json.dumps(body) if body else ""))
    scan("curl")
    def reply(code, obj=""):
        save()
        text = obj if isinstance(obj, str) else json.dumps(obj)
        # "x": a sentinel the fake curl strips, so the shell's $(...) cannot drop the body's trailing newlines
        sys.stdout.buffer.write(f"{code}\\n{text}x".encode("utf-8"))
        sys.exit(0)
    if bad:
        event(bad)
        reply(400, {"message": bad})
    if auth != "owner":
        reply(401, {"message": "invalid token"})
    key = f"{method} {path}"
    answer = SC.get("responses", {}).get(key, [404, {"message": "not here"}])
    if isinstance(answer[0], list):  # one answer per call, in order; the last one repeats
        n = ST.setdefault("answered", {}).get(key, 0)
        ST["answered"][key] = n + 1
        answer = answer[min(n, len(answer) - 1)]
    code, obj = answer
    if obj == "ECHO_TOKEN":
        obj = SC.get("echo_prefix", "") + json.dumps({"message": "rejected header: Authorization: token " + tok})
    if obj == "BIG":  # an error body far over the script's 1 MiB bound for a response held in memory
        obj = "B" * (2 * 1024 * 1024)
    if obj == "ECHO_SECRET_AT_END":  # the value raw, as the body's LAST bytes (its own trailing newlines kept)
        obj = "bad value: " + json.loads(body)["data"]
    if obj == "ECHO_SECRET":
        v = json.loads(body)["data"]
        go = json.dumps(v, ensure_ascii=False)[1:-1]
        for a, b in (("<", "\\\\u003c"), (">", "\\\\u003e"), ("&", "\\\\u0026")):
            go = go.replace(a, b)
        obj = (SC.get("echo_prefix", "") + "raw " + v + " | ascii " + json.dumps(v)[1:-1]
               + " | utf8 " + json.dumps(v, ensure_ascii=False)[1:-1] + " | go " + go)
    reply(code, obj)
    """)

KUBE_PY = STATE_HELPERS + textwrap.dedent("""\
    args = os.environ["FAKE_ARGS"]
    stdin = sys.stdin.read()
    scan("kubectl")
    if " get pod" in " " + args:
        if SC.get("pods_missing"):
            sys.exit(0)
        if "cnpg.io/cluster=infra-pg" in args:
            # failover: the primary is infra-pg-6 at the first lookup and infra-pg-7 from the second on
            ST["pg_lookups"] = ST.get("pg_lookups", 0) + 1
            save()
            print("pod/infra-pg-7" if SC.get("failover") and ST["pg_lookups"] > 1 else "pod/infra-pg-6")
        elif "app.kubernetes.io/name=gitea" in args:
            print("pod/gitea-86f5679868-586wg")
        sys.exit(0)
    if "generate-access-token" in args:
        name = re.search(r"--token-name (\\S+)", args).group(1)
        scopes = re.search(r"--scopes (\\S+)", args).group(1)
        event(f"MINT {name} {scopes}")
        if SC.get("mint_fail"):
            print("Command error: boom", file=sys.stderr)
            sys.exit(1)
        tok = ("c0ffee%02d" % (len(ST["minted"]) + 1) + SC["mark"]).ljust(40, "e")
        ST["minted"][name] = tok
        save()
        # stall_mint: the token IS created in the pod, then the exec stream stalls, before or after the value
        if SC.get("stall_mint") == "before_output":
            sys.exit(99)
        print(tok)
        sys.stdout.flush()
        sys.exit(99 if SC.get("stall_mint") == "after_output" else 0)
    if "psql" in args:
        pod = re.search(r"exec -i (\\S+)", args).group(1)
        if SC.get("failover") and pod == "infra-pg-6":
            print("ERROR:  cannot execute DELETE in a read-only transaction", file=sys.stderr)
            sys.exit(1)
        if stdin.lower().startswith("delete"):
            name = re.search(r"and name='([^']+)'", stdin).group(1)
            event(f"DELETE {name}")
            event(f"DELETE-ON {pod}")
            event(f"SQL {stdin.strip()}")
            if SC.get("stall_delete"):  # the exec stream stalls before the delete reaches the database
                sys.exit(99)
            # revocation_ineffective: the row stays. api_still_accepts: the row goes, but the API still takes the
            # token (a cache), so only the 401 probe can tell.
            # stale_listing: the API refuses the token at once, but the listing still shows it.
            if not SC.get("revocation_ineffective") and name in ST["minted"]:
                if not SC.get("stale_listing"):
                    ST.setdefault("deleted", []).append(name)
                if not SC.get("api_still_accepts"):
                    ST["revoked"].append(ST["minted"][name])
            save()
            print("DELETE 1")
        elif "string_agg" in stdin:
            event("LIST")
            if SC.get("list_fails"):
                print("psql: error: connection lost", file=sys.stderr)
                sys.exit(2)
            live = [k for k in ST["minted"] if k not in ST.get("deleted", [])]
            print(",".join(["cc-admin-20260913"] + live))
        sys.exit(0)
    sys.exit(1)
    """)

RENOVATE_OK = {
    "PUT /repos/cchifor/relay/collaborators/renovate-bot": [204, ""],
    "PUT /repos/cchifor/relay/topics/renovate": [204, ""],
}


class FakesNotFirst(RuntimeError):
    """Raised BEFORE the script runs when a real kubectl or curl would be used (2026-10-07 incident)."""


@unittest.skipIf(BASH is None, "bash not available")
class GiteaOwnerOpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bin = os.path.join(self.tmp, "bin")
        self.dir = os.path.join(self.tmp, "fake")
        self.cwd = os.path.join(self.tmp, "cwd")       # the script's working directory: must stay empty
        self.tmpdir = os.path.join(self.tmp, "tmpdir")  # its TMPDIR: the private temp dir must be gone after
        self.ops = os.path.join(self.tmp, "ops")        # ad-hoc ops files and their bodies
        for d in (self.bin, self.dir, self.cwd, self.tmpdir, self.ops):
            os.makedirs(d)
        for name, src in (("curl", FAKE_CURL), ("kubectl", FAKE_KUBECTL)):
            p = os.path.join(self.bin, name)
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(src)
            os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        for name, src in (("respond.py", RESPOND_PY), ("kube.py", KUBE_PY)):
            with open(os.path.join(self.dir, name), "w", encoding="utf-8", newline="\n") as f:
                f.write(src)
        for f in ("argv.curl", "argv.kubectl", "events"):
            open(os.path.join(self.dir, f), "w").close()
        self.scenario()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- scenario, ops files and run -------------------------------------------------------------------------
    def scenario(self, **kw):
        sc = {"responses": dict(RENOVATE_OK), "mark": MARK}
        sc.update(kw)
        with open(os.path.join(self.dir, "scenario.json"), "w", encoding="utf-8") as f:
            json.dump(sc, f)

    def ops_file(self, text, name="t.ops", bodies=None):
        """An ad-hoc ops file (and body files next to it); returns its path."""
        for rel, content in (bodies or {}).items():
            p = os.path.join(self.ops, *rel.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
        p = os.path.join(self.ops, name)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(textwrap.dedent(text))
        return p

    def env(self, path_first=True):
        """The script's environment. The fakes' bin dir goes FIRST on PATH, joined with os.pathsep in the native
        form (Git Bash converts a native Windows PATH; a drive-colon path joined with ':' would be split).
        Second line of defence, should a real tool ever be reached anyway: no kubeconfig and a dead HTTPS proxy."""
        e = dict(os.environ)
        e["PATH"] = (self.bin + os.pathsep + e["PATH"]) if path_first else e["PATH"]
        e["FAKE_DIR"] = self.dir.replace("\\", "/")
        e["FAKE_PY"] = sys.executable.replace("\\", "/")  # CI runners may have python3 only
        e["TMPDIR"] = self.tmpdir
        e["KUBECONFIG"] = os.path.join(self.tmp, "no-such-kubeconfig")
        for proxy in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            e[proxy] = "http://127.0.0.1:9"
        e.pop("NO_PROXY", None)
        e.pop("no_proxy", None)
        return e

    def resolved_tools(self, env, prelude=""):
        """Where bash resolves kubectl and curl under ENV (after the shell PRELUDE), as native paths."""
        probe = prelude + ('for t in kubectl curl; do p=$(command -v "$t") || p="<none>"; '
                           'if command -v cygpath >/dev/null 2>&1 && [ "$p" != "<none>" ]; then p=$(cygpath -m "$p"); fi; '
                           'echo "$t=$p"; done')
        out = subprocess.run([BASH, "-c", probe], capture_output=True, text=True, env=env, timeout=30).stdout
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    def assert_fakes_first(self, env, prelude=""):
        """Abort unless every tool the script can reach the forge or the cluster with is a fake."""
        want = os.path.normcase(os.path.normpath(self.bin))
        tools = self.resolved_tools(env, prelude)
        for t in ("kubectl", "curl"):
            got = tools.get(t, "<none>")
            if got == "<none>" or os.path.normcase(os.path.normpath(os.path.dirname(got))) != want:
                raise FakesNotFirst(f"{t} resolves to {got}, not the fake in {self.bin}: refusing to run the script")

    def run_script(self, ops, *args, execute=True, env_extra=None, stdin=None, timeout=300):
        """Run the script on OPS; every run must leave the cwd and the temp dir empty. STDIN: None (/dev/null), the
        bytes to pipe in, or an open file descriptor (a pty, for the terminal tests)."""
        e = self.env()
        e.update(env_extra or {})
        self.assert_fakes_first(e)
        argv = [ops.replace("\\", "/"), *args] + (["--execute"] if execute else [])
        if stdin is None:
            feed = {"stdin": subprocess.DEVNULL}
        elif isinstance(stdin, int):
            feed = {"stdin": stdin}
        else:
            feed = {"input": stdin}
        r = subprocess.run([BASH, SCRIPT, *argv], capture_output=True, env=e, cwd=self.cwd, timeout=timeout, **feed)
        for stream in ("stdout", "stderr"):  # what text=True gave: decoded, universal newlines
            text = getattr(r, stream).decode("utf-8", "replace")
            setattr(r, stream, text.replace("\r\n", "\n").replace("\r", "\n"))
        self.assertEqual(os.listdir(self.cwd), [], "the script left files in the current directory")
        self.assertEqual(os.listdir(self.tmpdir), [], "the script left its temp dir behind")
        return r

    # -- log readers -----------------------------------------------------------------------------------------
    def read(self, name):
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return [line for line in f.read().splitlines() if line]

    def events(self):
        return self.read("events")

    def mints(self):
        """(name, scopes) per mint."""
        return [tuple(e.split(" ")[1:3]) for e in self.events() if e.startswith("MINT ")]

    def deletes(self):
        return [e[7:] for e in self.events() if e.startswith("DELETE ")]

    def owner_calls(self):
        """(method, path, body or None) per call the live owner token made."""
        out = []
        for e in self.events():
            if e.startswith("CALL owner "):
                parts = e.split(" ", 4)
                out.append((parts[2], parts[3], json.loads(parts[4]) if len(parts) > 4 else None))
        return out

    def minted_tokens(self):
        p = os.path.join(self.dir, "state.json")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return list(json.load(f)["minted"].values())

    def assert_no_token_in_argv_or_output(self, r):
        tokens = self.minted_tokens()
        for log in ("argv.curl", "argv.kubectl"):
            for line in self.read(log):
                for t in tokens:
                    self.assertNotIn(t, line, log)
        for t in tokens:
            self.assertNotIn(t, r.stdout + r.stderr)

    def assert_nothing_called(self, r, code=2):
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.assertEqual(self.read("argv.kubectl"), [], "no kubectl call before the input is valid")
        self.assertEqual(self.read("argv.curl"), [], "no curl call before the input is valid")
        self.assertEqual(self.events(), [])

    # -- the harness guard (2026-10-07: a hand-built PATH let a "read-only" run reach the real tools) -----------
    def test_harness_resolves_every_tool_to_the_fakes(self):
        tools = self.resolved_tools(self.env())
        for t in ("kubectl", "curl"):
            self.assertEqual(os.path.normcase(os.path.normpath(os.path.dirname(tools[t]))),
                             os.path.normcase(os.path.normpath(self.bin)), (t, tools))

    def test_harness_guard_aborts_when_the_fakes_are_not_first(self):
        with self.assertRaises(FakesNotFirst):
            self.assert_fakes_first(self.env(path_first=False))
        if os.name == "nt":
            # the incident's exact mistake, inside bash: a drive-colon dir prepended to the POSIX PATH with ':'
            prelude = 'PATH="%s:$PATH"; ' % self.bin.replace("\\", "/")
            with self.assertRaises(FakesNotFirst):
                self.assert_fakes_first(self.env(path_first=False), prelude)

    # -- dry run is the default: validate and print the plan, call nothing ---------------------------------
    def test_without_execute_it_is_a_dry_run(self):
        r = self.run_script(RENOVATE, "--var", "REPO=relay", execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DRY RUN", r.stdout)
        self.assertIn("PUT /repos/cchifor/relay/collaborators/renovate-bot", r.stdout)
        self.assertIn("owner-op-renovate-onboard-relay-<utc>-<random>, scopes write:repository", r.stdout)
        self.assert_nothing_called(r, code=0)

    def test_explicit_dry_run_flag_is_the_same(self):
        r = self.run_script(RENOVATE, "--var", "REPO=relay", "--dry-run", execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DRY RUN", r.stdout)
        self.assert_nothing_called(r, code=0)

    def test_dry_run_refuses_bad_input_like_the_real_run(self):
        r = self.run_script(RENOVATE, execute=False)  # no --var REPO
        self.assert_nothing_called(r)
        self.assertIn("${REPO} has no --var REPO=VALUE", r.stderr)

    # -- the shipped presets --------------------------------------------------------------------------------
    def test_presets_plan_exactly_the_recorded_calls(self):
        cases = (
            (RENOVATE, ["--var", "REPO=relay"], "owner-op-renovate-onboard-relay",
             ["1. PUT /repos/cchifor/relay/collaborators/renovate-bot  body renovate-onboard-collaborator.json "
              "{permission}  expect 204",
              "2. PUT /repos/cchifor/relay/topics/renovate  no body  expect 204"]),
            (TEMPLATE, [], "owner-op-repository-template-settings",
             ["1. PATCH /repos/cchifor/repository-template  body repository-template-settings.json {"
              + ", ".join(TEMPLATE_SETTINGS) + "}  expect 200"]),
            (REVIEWER, ["--var", "REPO=specpulse"], "owner-op-reviewer-onboard-specpulse",
             ["1. PUT /repos/cchifor/specpulse/collaborators/reviewer-claude  body reviewer-onboard-collaborator.json "
              "{permission}  expect 204",
              "2. PUT /repos/cchifor/specpulse/collaborators/reviewer-codex  body reviewer-onboard-collaborator.json "
              "{permission}  expect 204",
              "3. POST /repos/cchifor/specpulse/branch_protections  body reviewer-onboard-protection.json {"
              + ", ".join(REVIEWER_PROTECTION) + "}  expect 201"]),
            (REVIEWER_CHECK, ["--var", "REPO=home"], "owner-op-reviewer-onboard-check-home",
             ["1. PUT /repos/cchifor/home/collaborators/reviewer-claude  body reviewer-onboard-collaborator.json "
              "{permission}  expect 204",
              "2. PUT /repos/cchifor/home/collaborators/reviewer-codex  body reviewer-onboard-collaborator.json "
              "{permission}  expect 204",
              "3. POST /repos/cchifor/home/branch_protections  body reviewer-onboard-protection-check.json {"
              + ", ".join(REVIEWER_PROTECTION_CHECK) + "}  expect 201"]),
            (WB_OUTDATED, [], "owner-op-workbricks-main-allow-outdated",
             ["1. PATCH /repos/cchifor/workbricks/branch_protections/main  body workbricks-main-allow-outdated.json "
              "{block_on_outdated_branch}  expect 200"]),
            (SP_VERIFY_PG, [], "owner-op-specpulse-main-require-verify-pg",
             ["1. PATCH /repos/cchifor/specpulse/branch_protections/main  body "
              "specpulse-main-require-verify-pg.json {enable_status_check, status_check_contexts}  expect 200"]),
            (AILAB_MERGE, [], "owner-op-ailab-main-merge-rule",
             ["1. PATCH /repos/cchifor/ailab/branch_protections/main  body ailab-main-merge-rule.json {"
              + ", ".join(AILAB_MERGE_RULE) + "}  expect 200"]),
            (AILAB_MERGE_ROLLBACK, [], "owner-op-ailab-main-merge-rule-rollback",
             ["1. PATCH /repos/cchifor/ailab/branch_protections/main  body ailab-main-merge-rule-rollback.json {"
              + ", ".join(AILAB_MERGE_RULE) + "}  expect 200"]),
            # Read on one repository, and nothing else: no --var can point it at another repository.
            (RELEASE_READ, [], "owner-op-reviewer-release-read",
             ["1. PUT /repos/cchifor/reviewer/collaborators/reviewer-claude  body "
              "reviewer-release-read-collaborator.json {permission}  expect 204",
              "2. PUT /repos/cchifor/reviewer/collaborators/reviewer-codex  body "
              "reviewer-release-read-collaborator.json {permission}  expect 204"]),
            # ADR 0051, C6: read on cchifor/workbricks for the image signer's forge user, one call, no --var.
            (WB_RELEASE_READER, [], "owner-op-workbricks-release-reader",
             ["1. PUT /repos/cchifor/workbricks/collaborators/workbricks-release-reader  body "
              "workbricks-release-reader-collaborator.json {permission}  expect 204"]),
            # One secret, its value from stdin: 201 creates it, 204 replaces it (Gitea 28 CreateOrUpdateSecret).
            (SECRET_SET, list(SECRET_ARGS), "owner-op-actions-secret-set-workbricks-REGISTRY_PASSWORD",
             [f"1. PUT {SECRET_PATH}  body {{data}} from stdin-secret  expect 201,204"]),
            # dsh's five entries, each deleted and then proved gone. No --var: it can name nobody else.
            (DSH_REMOVE, [], "owner-op-dsh-collaborator-remove",
             [f"{n}. {call}" for n, call in enumerate(
                 (c for path in DSH_PATHS for c in (f"DELETE {path}  no body  expect 204",
                                                    f"GET {path}  no body  expect 404")), 1)]),
        )
        for ops, args, name, lines in cases:
            with self.subTest(ops=os.path.basename(ops)):
                # a value on stdin for the stdin-secret preset; the others never read it
                r = self.run_script(ops, *args, execute=False, stdin=b"fake-secret-value-for-tests\n")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(f"{len(lines)} call(s)", r.stdout)
                # The whole scope list, not a prefix of it: an added scope must fail the test.
                head = [l for l in r.stdout.splitlines() if f"{name}-<utc>-<random>, scopes " in l]
                self.assertEqual(len(head), 1, r.stdout)
                self.assertTrue(head[0].endswith(f"{name}-<utc>-<random>, scopes write:repository"), head[0])
                plan = [m.group(1) for l in r.stdout.splitlines()
                        for m in [re.match(r"\[[^]]*\]\s+(\d+\. .*)$", l)] if m]
                self.assertEqual(plan, lines)
        self.assertEqual(self.read("argv.kubectl"), [])
        self.assertEqual(self.read("argv.curl"), [])

    def planned(self, r):
        """The calls a dry run printed, without their numbers."""
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_nothing_called(r, code=0)
        return [m.group(1) for l in r.stdout.splitlines() for m in [re.match(r"\[[^]]*\]\s+\d+\. (.*)$", l)] if m]

    def test_old_accounts_removal_plans_a_delete_and_a_proof_for_each_of_the_nine(self):
        # Gitea answers a DELETE with 204 for a name that is no collaborator too, so each one is followed by a GET that must
        # answer 404. The names stand in the file, not in --var: a wrong or repeated one would pass without a sign.
        r = self.run_script(OLD_REMOVE, execute=False)
        path = "/repos/cchifor/ailab/collaborators/"
        self.assertEqual(self.planned(r), [l for n in OLD_NINE for l in (f"DELETE {path}{n}  no body  expect 204",
                                                                        f"GET {path}{n}  no body  expect 404")])
        self.assertIn("18 call(s)", r.stdout)
        self.assertIn("owner-op-ailab-old-accounts-remove-<utc>-<random>, scopes write:repository\n", r.stdout)

    def test_old_accounts_removal_is_the_file_that_ran(self):
        # The file is the record of the run on 2026-12-26 at 12:05Z, so it must stay the bytes that ran, comments included.
        with open(OLD_REMOVE, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(),
                             "68c423516d65409bf46a6914fc1784938284d30e749e7f5169b10cf9cc9d8952")

    def test_old_accounts_restore_takes_one_of_the_nine_and_no_other_name(self):
        for n in OLD_NINE:
            with self.subTest(n):
                r = self.run_script(OLD_RESTORE, "--var", f"ACCOUNT={n}", execute=False)
                self.assertEqual(self.planned(r), [f"PUT /repos/cchifor/ailab/collaborators/{n}  body "
                                                   "ailab-old-accounts-restore.json {permission}  expect 204"])
        with open(os.path.join(PRESETS, "ailab-old-accounts-restore.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"permission": "write"})
        # Real accounts of the forge, a near miss and another case: with --execute, and still no token and no PUT.
        for n in ("renovate-bot", "agentforge-ci-bot", "reviewer-claude", "ops-bot2", "Ops-Bot"):
            with self.subTest(n):
                r = self.run_script(OLD_RESTORE, "--var", f"ACCOUNT={n}")
                self.assert_nothing_called(r)
                self.assertIn(f"--var ACCOUNT: '{n}' is not one of the values ailab-old-accounts-restore.ops allows", r.stderr)

    def test_old_accounts_readout_says_what_is_left_and_when_it_found_no_repository(self):
        with open(OLD_READOUT, encoding="utf-8") as f:
            sql = f.read()
        code = "\n".join(l for l in sql.splitlines() if not l.startswith("--"))
        self.assertNotRegex(code.lower(), r"\b(insert|update|delete|alter|drop|create|grant|truncate)\b")
        # The shipped query itself, on the columns of Gitea's tables it reads. SQLite knows neither PostgreSQL's date
        # functions nor (before 3.44) concat; the rest of the query means the same in both.
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.create_function("concat", -1, lambda *a: "".join("" if x is None else str(x) for x in a))
        db.create_function("to_timestamp", 1, lambda s: s)
        db.create_function("to_char", 2, lambda s, _: None if s is None else time.strftime("%Y-%m-%d", time.gmtime(s)))
        db.executescript("""
            create table "user" (id, lower_name, is_admin default 0, is_active default 1, prohibit_login default 0);
            create table repository (id, owner_id, lower_name);
            create table collaboration (repo_id, user_id, mode);
            create table access (repo_id, user_id, mode);
            create table team (id, org_id, lower_name, includes_all_repositories);
            create table team_user (org_id, team_id, uid);
            create table team_repo (team_id, repo_id);
            create table team_unit (team_id, type, access_mode);
            create table access_token (uid, created_unix, updated_unix);
            create table commit_status (creator_id, repo_id, created_unix);
            create table issue (id, repo_id, is_pull, is_closed);
            create table review (issue_id, reviewer_id, type, official, dismissed);
            insert into "user" (id, lower_name) values (1, 'cchifor'), (2, 'somebody'), (3, 'renovate-bot');
            insert into repository values (50, 1, 'ailab'), (51, 1, 'other');
            insert into collaboration values (50, 3, 2);
            insert into issue values (900, 50, 1, 0), (901, 50, 1, 1), (902, 51, 1, 0);
            -- Teams: one covers the repository by name, the owners, one covers every repository, one covers another.
            insert into team values (70, 1, 'crew', 0), (71, 1, 'owners', 1), (72, 1, 'all', 1), (73, 1, 'elsewhere', 0);
            insert into team_repo values (70, 50), (73, 51);
            insert into team_unit values (70, 1, 2), (70, 3, 2), (72, 1, 1), (72, 3, 2), (73, 1, 2), (73, 3, 2);""")
        ids = {n: 10 + i for i, n in enumerate(OLD_NINE)}
        for n, uid in ids.items():
            if n == "tester-bot":  # an account that is gone altogether
                continue
            db.execute('insert into "user" (id, lower_name) values (?, ?)', (uid, n))
            for table in ("collaboration", "access"):
                db.execute(f"insert into {table} values (50, ?, 2)", (uid,))
        teams = {"planner-bot": (70, 2, 2), "reviewer-bot": (71, 4, 4), "conductor-bot": (72, 1, 2), "af-reviewer": (73, 0, 0)}
        for n, (team, _, _) in teams.items():
            db.execute("insert into team_user values (1, ?, ?)", (team, ids[n]))
        day = 1791547200  # 2026-10-09 12:00Z; a token that was never used has the same time twice
        db.executemany("insert into access_token values (?, ?, ?)",
                       [(ids["ops-bot"], day, day), (ids["impl-bot"], day - 864000, day), (ids["impl-bot"], day, day)])
        db.executemany("insert into commit_status values (?, ?, ?)", [(ids["impl-bot"], 50, day), (ids["ops-bot"], 51, day)])
        last = {"ops-bot": "tokens 1, token_last_used never, status_last never",
                "impl-bot": "tokens 2, token_last_used 2026-10-09, status_last 2026-10-09"}
        # An approval counts while it is official and not dismissed, on an open pull request of this repository.
        db.executemany("insert into review values (?, ?, ?, ?, ?)",
                       [(900, ids["ops-bot"], 1, 1, 0), (900, ids["ops-bot"], 1, 0, 0), (900, ids["ops-bot"], 1, 1, 1),
                        (900, ids["ops-bot"], 3, 1, 0), (901, ids["ops-bot"], 1, 1, 0), (902, ids["ops-bot"], 1, 1, 0)])

        def readout():
            rows = [tuple(row) for s in code.split(";") if s.strip() for row in db.execute(s)]
            return ([row[1:] for row in rows if row[0] == "collaborator"],
                    {row[1]: row[2] for row in rows if row[0] == "account"})

        collaborators, accounts = readout()
        self.assertEqual(set(accounts), set(OLD_NINE), "the read-out proves the same nine")
        self.assertEqual(dict(collaborators), {n: "mode 2" for n in OLD_NINE[:-1]} | {"renovate-bot": "mode 2"})
        for n in OLD_NINE[:-1]:
            _, code_mode, pulls_mode = teams.get(n, (None, 0, 0))
            self.assertIn(f"entry 2, team_code {code_mode}, team_pulls {pulls_mode}, access 2, "
                          f"approvals_open {int(n == 'ops-bot')}, ", accounts[n], n)
            self.assertTrue(accounts[n].endswith(
                last.get(n, "tokens 0, token_last_used never, status_last never")), (n, accounts[n]))
        self.assertEqual(accounts["tester-bot"], "NO SUCH ACCOUNT")
        # Afterwards. What a team gives stays, and shows. Gitea's own table is read as well: a row left there is access,
        # whatever the entry says.
        db.execute("delete from collaboration where user_id >= 10")
        db.execute("delete from access where user_id <> ?", (ids["impl-bot"],))
        collaborators, accounts = readout()
        self.assertEqual(collaborators, [("renovate-bot", "mode 2")])
        for n in OLD_NINE[:-1]:
            _, code_mode, pulls_mode = teams.get(n, (None, 0, 0))
            self.assertIn(f"entry 0, team_code {code_mode}, team_pulls {pulls_mode}, access {2 * (n == 'impl-bot')}, ",
                          accounts[n], n)
        # Another name, or another database: no zero that reads like a proof.
        db.execute("update repository set lower_name = 'ailab-renamed' where id = 50")
        collaborators, accounts = readout()
        self.assertEqual(collaborators, [])
        self.assertEqual(accounts, {n: "REPOSITORY NOT FOUND: this proves nothing" for n in OLD_NINE})

    def test_the_ailab_merge_styles_allow_no_rebase_and_change_nothing_else(self):
        # The forge signs what a rebase writes, merged or not (docs/runbooks/gitea-merge-signing.md). What the pinned Gitea
        # does with this body: scripts/tests/test-gitea-merge-signing.sh.
        ops = os.path.join(PRESETS, "ailab-merge-styles.ops")
        body = {"allow_rebase": False, "allow_rebase_explicit": False, "allow_fast_forward_only_merge": False,
                "allow_rebase_update": False, "allow_merge_update": True, "default_update_style": "merge"}
        with open(ops[:-len("ops")] + "json", "rb") as f:
            raw = f.read()
        self.assertNotIn(b"\r", raw)
        self.assertEqual(json.loads(raw), body)
        self.assertTrue(all(isinstance(v, (bool, str)) for v in json.loads(raw).values()), "JSON booleans, not 0 and 1")
        with open(ops, "rb") as f:
            self.assertNotIn(b"\r", f.read())
        r = self.run_script(ops, execute=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("owner-op-ailab-merge-styles-<utc>-<random>, scopes write:repository\n", r.stdout)
        plan = [m.group(1) for l in r.stdout.splitlines() for m in [re.match(r"\[[^]]*\]\s+(\d+\. .*)$", l)] if m]
        self.assertEqual(plan, ["1. PATCH /repos/cchifor/ailab  body ailab-merge-styles.json {" + ", ".join(body)
                                + "}  expect 200"])
        self.assertEqual(self.read("argv.kubectl") + self.read("argv.curl"), [])

    def test_shipped_preset_files_are_lf_and_hold_the_recorded_settings(self):
        for name in ("renovate-onboard.ops", "renovate-onboard-collaborator.json",
                     "repository-template-settings.ops", "repository-template-settings.json",
                     "ailab-old-accounts-remove.ops", "ailab-old-accounts-readout.sql",
                     "ailab-old-accounts-restore.ops", "ailab-old-accounts-restore.json",
                     "reviewer-onboard.ops", "reviewer-onboard-collaborator.json",
                     "reviewer-onboard-protection.json", "reviewer-onboard-check.ops",
                     "reviewer-onboard-protection-check.json", "required-contexts-home.txt",
                     "workbricks-main-allow-outdated.ops", "workbricks-main-allow-outdated.json",
                     "reviewer-release-read.ops", "reviewer-release-read-collaborator.json",
                     "workbricks-release-reader.ops", "workbricks-release-reader-collaborator.json",
                     "specpulse-main-require-verify-pg.ops", "specpulse-main-require-verify-pg.json",
                     "required-contexts-specpulse.txt", "actions-secret-set.ops",
                     "reviewer-policy-put.ops", "dsh-collaborator-remove.ops", "dsh-collaborator-readout.sql"):
            with open(os.path.join(PRESETS, name), "rb") as f:
                self.assertNotIn(b"\r", f.read(), name)
        # One call, the value from stdin only: the path takes the repository and the secret's NAME, never its value.
        with open(SECRET_SET, encoding="utf-8") as f:
            lines = [l for l in f.read().splitlines() if l.startswith("# scopes:") or (l and not l.startswith("#"))]
        self.assertEqual(lines, ["# scopes: write:repository",
                                 "PUT /repos/cchifor/${REPO}/actions/secrets/${SECRET} stdin-secret 201,204"])
        # ONE field: a partial PATCH keeps every other setting of the rule.
        with open(os.path.join(PRESETS, "workbricks-main-allow-outdated.json"), encoding="utf-8") as f:
            body = json.load(f)
        self.assertEqual(list(body), ["block_on_outdated_branch"])
        self.assertIs(body["block_on_outdated_branch"], False)  # the JSON boolean, not 0
        # The whole list: Gitea replaces status_check_contexts whole, so dropping one here would stop requiring it.
        with open(os.path.join(PRESETS, "specpulse-main-require-verify-pg.json"), encoding="utf-8") as f:
            body = json.load(f)
        self.assertEqual(body, {"enable_status_check": True, "status_check_contexts": [
            "CI / verify (pull_request)", "CI / browser (pull_request)", "CI / verify-pg (pull_request)"]})
        self.assertIs(body["enable_status_check"], True)  # the JSON boolean, not 1
        # The owner merge gate knows every context the PATCH makes required (it may know more).
        with open(os.path.join(PRESETS, "required-contexts-specpulse.txt"), encoding="utf-8") as f:
            listed = {line.strip() for line in f if line.strip() and not line.lstrip().startswith("#")}
        self.assertLessEqual(set(body["status_check_contexts"]), listed)
        with open(os.path.join(PRESETS, "reviewer-release-read-collaborator.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"permission": "read"})
        with open(os.path.join(PRESETS, "workbricks-release-reader-collaborator.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"permission": "read"})
        with open(os.path.join(PRESETS, "repository-template-settings.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), TEMPLATE_SETTINGS)
        with open(os.path.join(PRESETS, "renovate-onboard-collaborator.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"permission": "write"})
        with open(os.path.join(PRESETS, "reviewer-onboard-collaborator.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"permission": "write"})
        # Key order too: the dry-run plan prints the top-level keys in file order.
        with open(os.path.join(PRESETS, "reviewer-onboard-protection.json"), encoding="utf-8") as f:
            body = json.load(f)
        self.assertEqual(body, REVIEWER_PROTECTION)
        self.assertEqual(list(body), list(REVIEWER_PROTECTION))
        # The template-v2 variant: the same rule, the same key order, only the status context differs.
        with open(os.path.join(PRESETS, "reviewer-onboard-protection-check.json"), encoding="utf-8") as f:
            check = json.load(f)
        self.assertEqual(check, REVIEWER_PROTECTION_CHECK)
        self.assertEqual(list(check), list(REVIEWER_PROTECTION))
        self.assertEqual({k for k in check if check[k] != body[k]}, {"status_check_contexts"})
        # Both presets mint with the same scopes line and make the same calls in the same order; only the protection
        # body's file name differs. (The dry-run test above also refuses an added scope.)
        def calls(path):
            with open(path, encoding="utf-8") as f:
                return [l for l in f.read().splitlines() if l.startswith("# scopes:") or (l and not l.startswith("#"))]
        ops, ops_check = calls(REVIEWER), calls(REVIEWER_CHECK)
        self.assertEqual(ops[0], "# scopes: write:repository")
        self.assertEqual(ops_check[:-1], ops[:-1])
        self.assertEqual(ops[-1], "POST /repos/cchifor/${REPO}/branch_protections reviewer-onboard-protection.json 201")
        self.assertEqual(ops_check[-1],
                         "POST /repos/cchifor/${REPO}/branch_protections reviewer-onboard-protection-check.json 201")
        # gitea-owner-merge.sh's gate for cchifor/home requires exactly the context the rule requires.
        with open(os.path.join(PRESETS, "required-contexts-home.txt"), encoding="utf-8") as f:
            contexts = [l for l in f.read().splitlines() if l.strip() and not l.lstrip().startswith("#")]
        self.assertEqual(contexts, check["status_check_contexts"])
        with open(TEMPLATE, encoding="utf-8") as f:
            self.assertIn(".gitea/branch-protection.json", f.read(), "point at where the protection is recorded")

    # -- dsh leaves (the new policy.json: test_reviewer_policy_edit.py) ---------------------------------------
    def test_the_policy_put_does_not_run_from_the_repository(self):
        # The request is private and is not here: without it nothing is minted.
        self.assert_nothing_called(self.run_script(os.path.join(PRESETS, "reviewer-policy-put.ops")))

    def test_dsh_removal_passes_twice_and_stops_when_an_entry_is_still_there(self):
        gone = {**{f"DELETE {path}": [204, ""] for path in DSH_PATHS}, **{f"GET {path}": [404, ""] for path in DSH_PATHS}}
        for run in ("first", "second"):  # the forge answers both the same way
            with self.subTest(run):
                self.scenario(responses=gone)
                r = self.run_script(DSH_REMOVE)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for f in ("argv.curl", "argv.kubectl", "events"):
            open(os.path.join(self.dir, f), "w").close()
        self.scenario(responses={**gone, f"GET {DSH_PATHS[1]}": [204, ""]})
        r = self.run_script(DSH_REMOVE)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertEqual([(m, p) for m, p, _ in self.owner_calls()],
                         [(m, path) for path in DSH_PATHS[:2] for m in ("DELETE", "GET")])

    def test_dsh_readout_shows_the_five_entries_before_and_none_after(self):
        with open(DSH_READOUT, encoding="utf-8") as f:
            sql = f.read()
        code = "\n".join(l for l in sql.splitlines() if not l.startswith("--"))
        self.assertNotRegex(code.lower(), r"\b(insert|update|delete|alter|drop|create|grant|truncate)\b")
        # The shipped query itself, on the columns of Gitea's tables it reads (SQLite has no concat before 3.44).
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.create_function("concat", -1, lambda *a: "".join("" if x is None else str(x) for x in a))
        db.executescript("""
            create table "user" (id, lower_name, is_admin);
            create table repository (id, owner_id, lower_name);
            create table collaboration (repo_id, user_id, mode);
            create table access (repo_id, user_id, mode);
            create table team_user (uid, team_id);
            create table issue (id, is_pull, is_closed);
            create table review (issue_id, reviewer_id, type, official, dismissed);
            insert into "user" values (1, 'cchifor', 0), (2, 'renovate-bot', 0);
            insert into repository values (10, 1, 'ailab'), (11, 1, 'llm-router'), (12, 1, 'dsh-team-conductor'),
              (13, 1, 'cloudlab'), (14, 1, 'platform'), (15, 9, 'notes');
            insert into collaboration values (10, 2, 2);
            insert into access values (10, 2, 2);
            insert into issue values (20, 1, 0), (21, 1, 1);""")

        def readout():
            rows = [row for s in code.split(";") if s.strip() for row in db.execute(s).fetchall()]
            return ({name: text for kind, name, text in rows if kind == "entry"},
                    [text for kind, _, text in rows if kind == "account"])

        self.assertEqual(readout(), ({}, ["NO SUCH ACCOUNT: this proves nothing"]))
        modes = {10: 2, 11: 2, 12: 3, 13: 1, 14: 1}
        db.execute("""insert into "user" values (9, 'dsh', 0)""")
        for table in ("collaboration", "access"):
            db.executemany(f"insert into {table} values (?, 9, ?)", modes.items())
        db.execute("insert into access values (15, 9, 4)")  # its own repository is no access to somebody else's
        # One approval counts: official, not dismissed, on an open pull request.
        db.executemany("insert into review values (?, 9, ?, ?, ?)",
                       [(20, 1, 1, 0), (20, 1, 0, 0), (20, 1, 1, 1), (20, 3, 1, 0), (21, 1, 1, 0)])
        entries, account = readout()
        before = re.search(r"Before, exactly:\n--\s+(.*?)\.\n", sql).group(1)
        self.assertEqual(entries, {n: f"mode {m}" for n, m in (e.split() for e in before.split(", "))},
                         "the query shows what the header says it must show")
        self.assertEqual(set(entries), {f"cchifor/{repo}" for repo in DSH_REPOS}, "the removal names the same five")
        self.assertEqual(account, ["id 9, entries 5, teams 0, access 5, own_repositories 1, approvals_open 1, site_admin 0"])
        db.execute("delete from collaboration where user_id = 9")
        db.execute("delete from access where user_id = 9 and repo_id = 10")
        db.execute("insert into team_user values (9, 7)")
        self.assertEqual(readout(), ({}, ["id 9, entries 0, teams 1, access 4, own_repositories 1, approvals_open 1, "
                                          "site_admin 0"]), "what a team or Gitea's own table still gives shows")

    def test_path_rule_is_gitea_api_sh_s(self):
        with open(os.path.join(REPO, "scripts", "gitea-api.sh"), encoding="utf-8") as f:
            api = re.search(r"^PATH_RE='(.*)'$", f.read(), re.M).group(1)
        with open(SCRIPT, encoding="utf-8") as f:
            op = re.search(r"^PATH_RE = r'(.*)'$", f.read(), re.M).group(1)
        self.assertEqual(op, api)

    def test_ailab_merge_rule_changes_nine_fields_and_its_rollback_is_the_inverse(self):
        def raw(name):
            with open(os.path.join(PRESETS, name), "rb") as f:
                data = f.read()
            self.assertNotIn(b"\r", data, name)
            return data.decode("utf-8")
        for name in ("ailab-main-merge-rule.ops", "ailab-main-merge-rule-rollback.ops"):
            raw(name)
        body = json.loads(raw("ailab-main-merge-rule.json"))
        # Exactly these fields: teams, deploy keys, force push, the number of approvals, protected_file_patterns and the admin
        # override are not sent, so Gitea leaves them alone. `is`: the JSON boolean, not 1.
        self.assertEqual(body, AILAB_MERGE_RULE)
        self.assertEqual(list(body), list(AILAB_MERGE_RULE))
        self.assertIs(body["enable_merge_whitelist"], True)
        self.assertIs(body["enable_status_check"], True)
        self.assertIs(body["enable_approvals_whitelist"], True)
        self.assertIn("chifor", body["merge_whitelist_usernames"], "without the owner, nobody could use the override")
        self.assertEqual(body["approvals_whitelist_username"], body["merge_whitelist_usernames"],
                         "the accounts that merge are the ones whose approval counts")
        back = json.loads(raw("ailab-main-merge-rule-rollback.json"))
        self.assertEqual(list(back), list(body), "the inverse touches the same fields, and no other")
        self.assertIs(back["enable_merge_whitelist"], False)
        self.assertIs(back["enable_status_check"], False)
        self.assertIs(back["enable_approvals_whitelist"], False)
        self.assertEqual((back["merge_whitelist_usernames"], back["status_check_contexts"], back["approvals_whitelist_username"]),
                         ([], [], []))
        # Only the owner pushes to main, and the way back is what was there on 2026-12-26. The two switches go along, both `true`:
        # Gitea ignores enable_push_whitelist without enable_push, and `false` in either would also reset the deploy keys'
        # field, and in the second open main to every writer.
        for sent, users in ((body, ["chifor"]), (back, ["chifor", "gitea_admin"])):
            self.assertIs(sent["enable_push"], True)
            self.assertIs(sent["enable_push_whitelist"], True)
            self.assertEqual(sent["push_whitelist_usernames"], users)
        # The owner merge gate refuses a live rule that requires a context its file lacks: the two lists are one.
        listed = [l for l in raw("required-contexts-ailab.txt").splitlines() if l.strip() and not l.startswith("#")]
        self.assertEqual(listed, body["status_check_contexts"])

    def test_ailab_required_contexts_are_the_names_gitea_builds_from_the_workflows(self):
        # Gitea waits for ever for a named context that nothing reports, so a renamed workflow or job would hold every
        # merge. A context is "<workflow name> / <job name> (<event>)". A workflow that a path filter left out does not
        # wait: Gitea 28.4.0 posts `skipped`, which counts as passed. That the first three have no filter is
        # test_promrule_spec.py's WorkflowTriggers, and the other three its SuitesBesideManifests.
        built = []
        for name in ("manifests.yaml", "rules-lint.yaml", "script-tests.yaml", "s2s-phase4.yaml", "edge-runtime.yaml",
                     "workbricks-c1-provision.yaml"):
            with open(os.path.join(REPO, ".gitea", "workflows", name), encoding="utf-8") as f:
                text = f.read()
            jobs = text[text.index("\njobs:\n"):]
            self.assertEqual(len(re.findall(r"(?m)^  [A-Za-z0-9_-]+:[ \t]*$", jobs)), 1, f"{name}: one job")
            self.assertNotRegex(jobs, r"(?m)^    if:", f"{name}: a job-level `if:` can skip, and skipped counts as passed")
            self.assertNotRegex(jobs, r"(?m)^    (strategy|uses):", f"{name}: a matrix or a called workflow reports other "
                                "names than the rule requires, and the merge waits for ever: owner-credentials.md, "
                                "\"Renaming, removing or splitting\"")
            workflow = re.findall(r"(?m)^name: (\S.*)$", text)
            job = re.findall(r"(?m)^    name: (\S.*)$", jobs)
            self.assertEqual((len(workflow), len(job)), (1, 1), name)
            built.append(f"{workflow[0]} / {job[0]} (pull_request)")
        named = [c for c in AILAB_MERGE_RULE["status_check_contexts"] if not re.search(r"[*?\[\]{}\\]", c)]
        self.assertEqual(named, built)
        self.assertEqual(AILAB_MERGE_RULE["status_check_contexts"], named + ["* (pull_request)"])

    def test_ailab_rule_does_not_count_the_status_a_job_posts_about_itself(self):
        # Gitea starts no workflow for a pull request of a job's own token, so such a job records its own checks as a status. If
        # the rule matched that name, the job would vouch for its own change. Gitea 28.4.0 compiles every entry as a glob and names
        # no separator (services/pull/commit_status.go:37), so `*` takes any text, a slash and a space too
        # (modules/glob/glob.go:102-104, 162). An entry of the one form that is allowed here, one `*` in front of a plain end,
        # therefore matches exactly the names with that end, and this test needs no matcher of its own.
        # Tried on a Gitea 28.4.0 with this rule and these names (2026-12-26), the three named checks green: the runner-scripts
        # check pending or failed: merge refused; skipped: merged. The (push) status or the job's own failed: merged, not counted.
        contexts = AILAB_MERGE_RULE["status_check_contexts"]
        for entry in contexts:
            self.assertRegex(entry, r"\A\*?[^*?\[\]{}\\!]+\Z", "a plain name, or one `*` in front of a plain end")
        def matched_by(context):
            return [e for e in contexts if (context.endswith(e[1:]) if e.startswith("*") else context == e)]
        self.assertEqual(matched_by(JOBS_OWN_STATUS), [])
        self.assertEqual(matched_by("script-tests / script unit tests (push)"), [])
        self.assertEqual(matched_by("runner-scripts / runner-scripts (pull_request)"), ["* (pull_request)"])
        with open(os.path.join(REPO, "docs", "runbooks", "owner-credentials.md"), encoding="utf-8") as f:
            self.assertIn(f"`{JOBS_OWN_STATUS}`", f.read(), "the runbook says what this status is worth")
        poster = os.path.join(REPO, "scripts", "relay_agent_forge.py")
        if os.path.exists(poster):
            with open(poster, encoding="utf-8") as f:
                self.assertEqual(re.findall(r"(?m)^CHECK_CONTEXT = (.*)$", f.read()), [json.dumps(JOBS_OWN_STATUS)],
                                 "another name: check it against the rule, then change it here and in the runbook")

    def test_ailab_read_out_only_reads_and_prints_every_empty_list_alike(self):
        with open(os.path.join(PRESETS, "ailab-branch-rules-readout.sql"), encoding="utf-8") as f:
            sql = "\n".join(l for l in f.read().splitlines() if not l.startswith("--"))
        statements = [s.strip() for s in sql.split(";") if s.strip()]
        self.assertEqual(len(statements), 2)
        for s in statements:  # it runs as the database's superuser
            self.assertRegex(s, r"\Aselect ")
            self.assertNotRegex(s, r"(?i)\b(insert|update|delete|merge|into|alter|drop|create|truncate|grant|call|do|copy)\b")
        # Gitea's writer turns a NULL list into null and an emptied one into []. Printed as they are, the runbook's
        # "eight lines and no other" would fail after a correct act, and so would the rollback's comparison.
        self.assertIn("case when e.value in ('null', '[]') then '' else e.value end", statements[0])
        # The override is the owner's alone only while neither review bot is a repository admin.
        self.assertIn("in ('reviewer-claude', 'reviewer-codex') or a.mode >= 3 or u.is_admin", statements[1])

    # -- the owner operation --------------------------------------------------------------------------------
    def test_execute_runs_the_calls_with_one_token_and_deletes_it(self):
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        mints = self.mints()
        self.assertEqual(len(mints), 1)
        name, scopes = mints[0]
        self.assertRegex(name, r"^owner-op-renovate-onboard-relay" + TOKEN_NAME_TAIL + "$")
        self.assertEqual(scopes, "write:repository")
        self.assertEqual(self.owner_calls(), [
            ("PUT", "/repos/cchifor/relay/collaborators/renovate-bot", '{"permission": "write"}'),
            ("PUT", "/repos/cchifor/relay/topics/renovate", None),
        ])
        self.assertEqual(self.deletes(), [name], "the minted token is the one deleted")
        self.assertIn("next use -> HTTP 401", r.stdout)  # the post-revocation proof
        self.assertIn("chifor tokens now: cc-admin-20260913", r.stdout)  # the remaining tokens, by name
        self.assertIn("DONE", r.stdout)
        self.assert_no_token_in_argv_or_output(r)

    def test_the_mint_runs_in_the_gitea_pod_for_the_owner(self):
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        argv = self.read("argv.kubectl")
        self.assertTrue(all(a.startswith("--context admin@ai ") for a in argv), argv)
        mint = [a for a in argv if "generate-access-token" in a]
        self.assertEqual(len(mint), 1)
        self.assertIn("-n gitea exec gitea-86f5679868-586wg -c gitea -- gitea admin user generate-access-token "
                      "--username chifor --token-name owner-op-renovate-onboard-relay-", mint[0])
        self.assertTrue(mint[0].endswith(" --scopes write:repository --raw"), mint[0])
        self.assertTrue(any("-n databases exec -i infra-pg-6 -c postgres -- psql" in a for a in argv), argv)
        lookups = [a for a in argv if " get pod " in a]
        self.assertTrue(lookups and all("--field-selector=status.phase=Running" in a for a in lookups), lookups)

    def test_execute_mints_with_exactly_the_declared_scopes(self):
        ops = self.ops_file("""\
            # scopes: write:repository, write:organization
            GET /orgs/cchifor - 200
            """)
        self.scenario(responses={"GET /orgs/cchifor": [200, {"username": "cchifor"}]})
        r = self.run_script(ops)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([s for _, s in self.mints()], ["write:repository,write:organization"])

    def test_token_is_sent_only_on_curl_stdin(self):
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        argv = self.read("argv.curl")
        self.assertEqual(len(argv), 3)  # two calls and the post-revocation proof
        for a in argv:
            self.assertTrue(a.startswith("-q "), a)  # no ~/.curlrc
            self.assertIn("--proto =https", a)
            self.assertIn("--max-redirs 0", a)
            self.assertIn("-H @-", a)
            self.assertIn(ORIGIN + "/", a)
            self.assertNotIn("Authorization", a)
        # the emulator saw the owner token on every call: it can only have come from stdin
        self.assertEqual(len(self.owner_calls()), 2)
        self.assert_no_token_in_argv_or_output(r)

    def test_token_is_used_only_between_mint_and_delete(self):
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ev = self.events()
        i_mint = next(i for i, e in enumerate(ev) if e.startswith("MINT "))
        i_del = next(i for i, e in enumerate(ev) if e.startswith("DELETE "))
        self.assertLess(i_mint, i_del)
        between = ev[i_mint + 1:i_del]
        self.assertTrue(between and all(e.startswith("CALL owner ") for e in between), between)
        self.assertFalse([e for e in ev[i_del:] if e.startswith("CALL owner ")])
        self.assertTrue(any(e.startswith("CALL revoked GET /user") for e in ev[i_del:]))

    def test_vars_fill_paths_and_bodies_and_name_the_token(self):
        ops = self.ops_file("""\
            # scopes: write:repository
            PATCH /repos/cchifor/${REPO} bodies/desc.json 200,201
            """, bodies={"bodies/desc.json": '{"description": "${DESC}", "website": "${REPO}.example"}\n'})
        self.scenario(responses={"PATCH /repos/cchifor/relay": [201, {}]})
        r = self.run_script(ops, "--var", "REPO=relay", "--var=DESC=a.b_c-1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.owner_calls()
        self.assertEqual([(m, p) for m, p, _ in calls], [("PATCH", "/repos/cchifor/relay")])
        self.assertEqual(json.loads(calls[0][2]), {"description": "a.b_c-1", "website": "relay.example"})
        # the token name carries the values, ordered by variable name (DESC before REPO)
        self.assertRegex(self.mints()[0][0], r"^owner-op-t-a\.b_c-1-relay" + TOKEN_NAME_TAIL + "$")

    def test_stops_at_the_first_unexpected_status_and_still_revokes(self):
        ops = self.ops_file("""\
            # scopes: write:repository
            PUT /repos/cchifor/a/topics/one - 204
            PUT /repos/cchifor/a/topics/two - 204
            PUT /repos/cchifor/a/topics/three - 204
            """)
        long_body = "X" * 300 + "TAIL-NEVER-PRINTED"
        self.scenario(responses={"PUT /repos/cchifor/a/topics/one": [204, ""],
                                 "PUT /repos/cchifor/a/topics/two": [403, long_body],
                                 "PUT /repos/cchifor/a/topics/three": [204, ""]})
        r = self.run_script(ops)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertEqual([p for _, p, _ in self.owner_calls()],
                         ["/repos/cchifor/a/topics/one", "/repos/cchifor/a/topics/two"], "the third is never made")
        out = r.stdout + r.stderr
        self.assertIn("2/3 PUT /repos/cchifor/a/topics/two -> HTTP 403, expected 204: " + "X" * 300, out)
        self.assertNotIn("TAIL-NEVER-PRINTED", out, "only the first 300 bytes of the body")
        self.assertIn("calls 3..3 not made", out)
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(self.deletes(), [self.mints()[0][0]])
        self.assertIn("next use -> HTTP 401", r.stdout)
        self.assert_no_token_in_argv_or_output(r)

    def test_a_response_that_echoes_the_token_is_redacted(self):
        self.scenario(responses={"PUT /repos/cchifor/relay/collaborators/renovate-bot": [400, "ECHO_TOKEN"]})
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("<owner token>", r.stderr)
        self.assertEqual(len(self.deletes()), 1)
        self.assert_no_token_in_argv_or_output(r)

    def test_a_transport_failure_stops_and_revokes(self):
        self.scenario(responses={"PUT /repos/cchifor/relay/collaborators/renovate-bot": ["EXIT7", ""]})
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("HTTP 000", r.stderr)
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(len(self.deletes()), 1)
        self.assertEqual([p for _, p, _ in self.owner_calls()], ["/repos/cchifor/relay/collaborators/renovate-bot"],
                         "the topic call is never made")
        self.assert_no_token_in_argv_or_output(r)

    def test_every_curl_call_is_bounded(self):
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        argv = self.read("argv.curl")
        self.assertEqual(len(argv), 3)  # two calls and the post-revocation proof
        for a in argv:
            self.assertIn("--connect-timeout 10", a)
            self.assertIn("--max-time 60", a)

    def test_a_stalled_call_ends_at_its_bound_and_the_token_is_deleted(self):
        # the server accepts the connection and never answers: the call must end at its deadline (curl exit 28)
        # instead of holding the live token, and the trap must then delete it
        self.scenario(responses={"PUT /repos/cchifor/relay/collaborators/renovate-bot": ["STALL", ""]})
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertFalse([e for e in self.events() if e.startswith("UNBOUNDED ")], "a call without --max-time")
        self.assertIn("HTTP 000", r.stderr)
        self.assertEqual([p for _, p, _ in self.owner_calls()], ["/repos/cchifor/relay/collaborators/renovate-bot"])
        self.assertEqual(self.deletes(), [self.mints()[0][0]])
        self.assertIn("next use -> HTTP 401", r.stdout)
        self.assert_no_token_in_argv_or_output(r)

    def test_two_runs_in_the_same_second_never_share_a_token_name(self):
        # A frozen clock: both runs read the same second, so only the random part keeps the names apart. With a
        # shared name, one run's delete-by-name would revoke the other run's live token.
        p = os.path.join(self.bin, "date")
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write('#!/usr/bin/env bash\ncase "$*" in *%Y%m%d%H%M%S*) echo 20261108120000;; *) echo 12:00:00Z;; esac\n')
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        for _ in range(2):
            r = self.run_script(RENOVATE, "--var", "REPO=relay")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        names = [n for n, _ in self.mints()]
        self.assertEqual(len(names), 2)
        for n in names:
            self.assertRegex(n, r"^owner-op-renovate-onboard-relay-20261108120000-[0-9a-f]{8}$")
        self.assertNotEqual(names[0], names[1])
        self.assertEqual(self.deletes(), names, "each run deletes its own token, and only it")

    def test_revocation_follows_a_primary_failover(self):
        # the primary moves between the mint and the revocation (the old one now refuses writes): the delete and
        # the listing must go to the new primary, so the run still confirms the revocation
        self.scenario(failover=True)
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DELETE-ON infra-pg-7", self.events())
        self.assertEqual(self.deletes(), [self.mints()[0][0]])
        self.assertIn("chifor tokens now: cc-admin-20260913", r.stdout)

    # -- stalled kubectl: every exec is bounded; an unknown mint outcome is never reported as a clean revocation --
    STALL_ENV = {"OWNER_OP_KUBECTL_TIMEOUT": "2"}

    def timed_run(self, *args):
        t0 = time.monotonic()
        r = self.run_script(*args, env_extra=self.STALL_ENV)
        return r, time.monotonic() - t0

    def test_a_mint_that_stalls_before_the_value_is_deleted_and_not_confirmed(self):
        self.scenario(stall_mint="before_output")
        r, elapsed = self.timed_run(RENOVATE, "--var", "REPO=relay")
        self.assertLess(elapsed, 45, "the stalled mint was not cut off")
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("the mint timed out after 2s", r.stderr)
        self.assertIn("REVOCATION NOT CONFIRMED", r.stderr)
        self.assertIn("may still complete in the pod", r.stderr)
        self.assertEqual(self.deletes(), [self.mints()[0][0]], "the token the pod created is deleted by name")
        self.assertEqual(self.owner_calls(), [])
        self.assertEqual(self.read("argv.curl"), [], "no value arrived: no call and no 401 probe")
        self.assert_no_token_in_argv_or_output(r)

    def test_a_mint_that_stalls_after_the_value_still_gets_the_401_probe(self):
        self.scenario(stall_mint="after_output")
        r, elapsed = self.timed_run(RENOVATE, "--var", "REPO=relay")
        self.assertLess(elapsed, 45)
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertEqual(self.owner_calls(), [], "an uncertain mint makes no call")
        self.assertEqual(self.deletes(), [self.mints()[0][0]])
        self.assertIn("next use -> HTTP 401", r.stdout)
        self.assertIn("may still complete in the pod", r.stderr)
        self.assert_no_token_in_argv_or_output(r)

    def test_a_timeout_that_ends_with_143_is_a_mint_that_timed_out(self):
        # BusyBox's `timeout` ends with the status of the program that it stopped (128 + TERM), and not with 124.
        for stall in ("before_output", "after_output"):
            with self.subTest(stall):
                self.tearDown()
                self.setUp()
                p = os.path.join(self.bin, "timeout")
                with open(p, "w", encoding="utf-8", newline="\n") as f:
                    f.write('#!/usr/bin/env bash\nreal=$(PATH=${PATH#*:}; command -v timeout)\n"$real" "$@"\nrc=$?\n'
                            '[ "$rc" -ne 124 ] || rc=143\nexit "$rc"\n')
                os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
                self.scenario(stall_mint=stall)
                r, elapsed = self.timed_run(RENOVATE, "--var", "REPO=relay")
                self.assertLess(elapsed, 45)
                self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
                self.assertIn("the mint timed out after 2s", r.stderr)
                self.assertIn("may still complete in the pod", r.stderr)
                self.assertEqual(self.owner_calls(), [], "an uncertain mint makes no call")
                self.assertEqual(self.deletes(), [self.mints()[0][0]])
                self.assert_no_token_in_argv_or_output(r)

    def test_a_delete_that_stalls_is_cut_off_and_not_confirmed(self):
        self.scenario(stall_delete=True)
        r, elapsed = self.timed_run(RENOVATE, "--var", "REPO=relay")
        self.assertLess(elapsed, 45, "the stalled delete was not cut off")
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("REVOCATION NOT CONFIRMED", r.stderr)
        self.assertIn("the database still lists it", r.stderr)
        self.assertIn("delete from access_token where", r.stderr)
        self.assert_no_token_in_argv_or_output(r)

    def test_without_a_working_timeout_nothing_is_minted(self):
        # Windows' timeout.exe, or none at all: refuse before the mint rather than run kubectl unbounded
        p = os.path.join(self.bin, "timeout")
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write("#!/usr/bin/env bash\necho 'ERROR: Invalid syntax.' >&2\nexit 1\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("needs coreutils timeout", r.stderr)
        self.assertEqual(self.mints(), [])
        self.assertEqual(self.read("argv.kubectl"), [])

    def test_a_bad_kubectl_timeout_is_refused(self):
        for bad in ("0", "abc", "1000", "-1"):
            with self.subTest(bad):
                r = self.run_script(RENOVATE, "--var", "REPO=relay", env_extra={"OWNER_OP_KUBECTL_TIMEOUT": bad})
                self.assert_nothing_called(r)
                self.assertIn("OWNER_OP_KUBECTL_TIMEOUT", r.stderr)

    def test_a_failed_mint_is_deleted_by_name_and_nothing_is_called(self):
        self.scenario(mint_fail=True)
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertEqual(len(self.mints()), 1)
        self.assertEqual(self.deletes(), [self.mints()[0][0]], "a half-made token is deleted by name")
        self.assertEqual(self.owner_calls(), [])
        self.assertEqual(self.read("argv.curl"), [], "no value, so no call and no 401 probe")

    def test_missing_pods_mint_nothing(self):
        self.scenario(pods_missing=True)
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("nothing minted", r.stderr)
        self.assertEqual(self.mints(), [])
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.read("argv.curl"), [])

    def test_unconfirmed_revocation_exits_5_and_prints_the_delete(self):
        for responses, label in ((RENOVATE_OK, "after success"),
                                 ({"PUT /repos/cchifor/relay/collaborators/renovate-bot": [500, "boom"]},
                                  "after a failed call")):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.scenario(revocation_ineffective=True, responses=responses)
                r = self.run_script(RENOVATE, "--var", "REPO=relay")
                self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
                self.assertIn("REVOCATION NOT CONFIRMED", r.stderr)
                name = self.mints()[0][0]
                sql = ("delete from access_token where uid=(select id from \"user\" where name='chifor') "
                       f"and name='{name}';")
                self.assertIn("\n  " + sql + "\n", r.stderr, "the exact psql delete to run")
                self.assertIn("SQL " + sql, self.events(), "it is the very statement the trap ran")
                self.assert_no_token_in_argv_or_output(r)

    def test_a_token_that_still_works_after_the_delete_is_not_confirmed(self):
        # the database no longer lists it, but its next use does not answer 401: the 401 probe alone catches it
        self.scenario(api_still_accepts=True,
                      responses=dict(RENOVATE_OK, **{"GET /user": [200, {"login": "chifor"}]}))
        r = self.run_script(RENOVATE, "--var", "REPO=relay")
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("its next use answered HTTP 200", r.stderr)
        self.assertNotIn("the database still lists it", r.stderr)
        self.assert_no_token_in_argv_or_output(r)

    def test_a_token_the_database_still_lists_or_cannot_list_is_not_confirmed(self):
        # its next use answers 401, but the listing shows it (or fails): the database check alone catches it
        for flag in ("stale_listing", "list_fails"):
            with self.subTest(flag):
                self.tearDown()
                self.setUp()
                self.scenario(**{flag: True})
                r = self.run_script(RENOVATE, "--var", "REPO=relay")
                self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
                self.assertIn("next use -> HTTP 401", r.stdout)
                self.assertIn("the database still lists it (or could not be read)", r.stderr)
                self.assertIn("delete from access_token where", r.stderr)

    # -- stdin-secret: the value comes from stdin and goes only into the request body ---------------------------
    def secret_scenario(self, responses=None, needles=(LEAK,), **kw):
        """The emulator answers the secret PUT, and every fake scans for the value (NEEDLES) while it runs."""
        self.scenario(responses=responses or {f"PUT {SECRET_PATH}": [201, ""]}, needles=list(needles),
                      scan_roots=[self.tmpdir, self.cwd, self.ops], **kw)

    def assert_secret_nowhere(self, r, scanned=True):
        """The value is in no argv the fakes saw, not in stdout or stderr, and (when the fakes ran) in no file
        and no process's argv or environment at any of their calls."""
        for log in ("argv.curl", "argv.kubectl"):
            for line in self.read(log):
                self.assertNotIn(LEAK, line, log)
        self.assertNotIn(LEAK, r.stdout + r.stderr)
        ev = self.events()
        self.assertEqual([e for e in ev if e.startswith("LEAK ")], [])
        if scanned:
            scans = [e for e in ev if e.startswith("SCAN ")]
            self.assertEqual({e.split()[1] for e in scans}, {"kubectl", "curl"}, ev)
            self.assertTrue(all(" work=yes " in e for e in scans), "the scans saw the script's temp dir")
            if os.path.isdir("/proc"):
                self.assertFalse([e for e in scans if e.endswith(" procs=0")], "the scans read /proc")

    def secret_input(self):
        return (FAKE_SECRET + "\n").encode("utf-8")

    def test_a_stdin_secret_reaches_the_body_exactly_and_nowhere_else(self):
        for code in (201, 204):  # Gitea 28: 201 created, 204 replaced
            with self.subTest(code=code):
                self.tearDown()
                self.setUp()
                self.secret_scenario({f"PUT {SECRET_PATH}": [code, ""]})
                r = self.run_script(SECRET_SET, *SECRET_ARGS, stdin=self.secret_input())
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assert_secret_nowhere(r)
                calls = self.owner_calls()
                self.assertEqual([(m, p) for m, p, _ in calls], [("PUT", SECRET_PATH)])
                self.assertEqual(json.loads(calls[0][2]), {"data": FAKE_SECRET}, "exactly, one newline stripped")
                self.assertIn(f"stdin-secret: {len(FAKE_SECRET.encode('utf-8'))} bytes read", r.stdout)
                self.assertIn(f"1/1 PUT {SECRET_PATH} -> HTTP {code}", r.stdout)
                name, scopes = self.mints()[0]
                self.assertRegex(name, r"^owner-op-actions-secret-set-workbricks-REGISTRY_PASSWORD" + TOKEN_NAME_TAIL + "$")
                self.assertEqual(scopes, "write:repository")
                self.assertEqual(self.deletes(), [name])
                self.assertIn("next use -> HTTP 401", r.stdout)
                # The token header and the body came in ONE config on curl's stdin, and nothing else was in it.
                ev = self.events()
                self.assertIn("CONFIG header,data-binary", ev)
                i = next(n for n, e in enumerate(ev) if e.startswith(f"CALL owner PUT {SECRET_PATH} "))
                after = [e for e in ev[i + 1:] if not e.startswith("LEAK ")]
                self.assertTrue(after and after[0].startswith("SCAN curl "), "a scan DURING the secret call")
                argv = [a for a in self.read("argv.curl") if a.endswith(" " + ORIGIN + SECRET_PATH)]
                self.assertEqual(len(argv), 1, self.read("argv.curl"))
                a = " " + argv[0] + " "
                self.assertTrue(argv[0].startswith("-q "), argv[0])
                for want in ("--proto =https", "--max-redirs 0", "--connect-timeout 10", "--max-time 60", "-X PUT",
                             "-H Content-Type: application/json", "-K -"):
                    self.assertIn(f" {want} ", a)
                for never in ("--data-binary", " -o ", "-H @-", "Authorization"):
                    self.assertNotIn(never, a)
                self.assert_no_token_in_argv_or_output(r)

    def test_a_dry_run_reads_a_piped_value_checks_it_and_calls_nothing(self):
        self.secret_scenario()
        r = self.run_script(SECRET_SET, *SECRET_ARGS, execute=False, stdin=self.secret_input())
        self.assert_nothing_called(r, code=0)
        self.assertIn("DRY RUN", r.stdout)
        self.assertIn(f"stdin-secret: {len(FAKE_SECRET.encode('utf-8'))} bytes read", r.stdout)
        self.assert_secret_nowhere(r, scanned=False)
        # it refuses what --execute refuses: here nothing on stdin at all
        r = self.run_script(SECRET_SET, *SECRET_ARGS, execute=False)
        self.assert_nothing_called(r)
        self.assertIn("stdin-secret: the value on stdin is empty", r.stderr)

    @unittest.skipIf(os.name == "nt", "needs a POSIX pty")
    def test_a_terminal_is_not_read_by_a_dry_run_and_refused_by_execute(self):
        import pty
        master, slave = pty.openpty()
        try:
            # a read would wait for typing: the run would then hit the 60 s timeout instead of returning
            r = self.run_script(SECRET_SET, *SECRET_ARGS, execute=False, stdin=slave, timeout=60)
            self.assert_nothing_called(r, code=0)
            self.assertIn("stdin-secret: not read: stdin is a terminal", r.stdout)
            r = self.run_script(SECRET_SET, *SECRET_ARGS, stdin=slave, timeout=60)
            self.assert_nothing_called(r)
            self.assertIn("stdin-secret: stdin is a terminal; pipe the value in", r.stderr)
        finally:
            os.close(master)
            os.close(slave)

    def test_a_bad_stdin_secret_value_is_refused_before_any_mint(self):
        cases = (
            (b"", "the value on stdin is empty"),
            (b"\n", "the value on stdin is empty"),
            (b"a" * 65537, "over 65536 bytes"),
            (b"a" * 65537 + b"\n", "over 65536 bytes"),
            (b"a" * 200000, "over 65536 bytes"),
            (b"fake-secret\x00x\n", "a NUL byte"),
            (b"fake-secret\r\n", "a CR"),
            (b"fake-secret\xff\n", "not UTF-8"),
            # 20000 bytes, but each one a 7-byte escape: over the config line every curl reads
            (b"\x01" * 20000, "over the 100000 bytes"),
        )
        for value, message in cases:
            with self.subTest(message=message, size=len(value)):
                self.tearDown()
                self.setUp()
                self.secret_scenario()
                r = self.run_script(SECRET_SET, *SECRET_ARGS, stdin=value)
                self.assert_nothing_called(r)
                self.assertIn(message, r.stderr)
                self.assertIn("refused; nothing called", r.stderr)
                self.assertNotIn(LEAK, r.stdout + r.stderr)

    def test_a_value_of_exactly_64_kib_is_accepted(self):
        for value in (b"a" * 65536, b"a" * 65536 + b"\n"):
            with self.subTest(size=len(value)):
                r = self.run_script(SECRET_SET, *SECRET_ARGS, execute=False, stdin=value)
                self.assert_nothing_called(r, code=0)
                self.assertIn("stdin-secret: 65536 bytes read", r.stdout)

    def test_a_second_stdin_secret_line_is_refused_before_any_mint(self):
        ops = self.ops_file("""\
            # scopes: write:repository
            PUT /repos/cchifor/x/actions/secrets/A stdin-secret 201,204
            PUT /repos/cchifor/x/actions/secrets/B stdin-secret 201,204
            """)
        r = self.run_script(ops, stdin=self.secret_input())
        self.assert_nothing_called(r)
        self.assertIn("a second stdin-secret line", r.stderr)
        self.assertNotIn(LEAK, r.stdout + r.stderr)

    def test_an_error_response_that_echoes_the_value_is_scrubbed(self):
        # The emulator echoes the value raw and JSON-escaped three ways. With 280 bytes in front, the 300-byte cut
        # falls inside the first copy: a cut made BEFORE the scrub would print the start of the value.
        for prefix in ("", "X" * 280):
            with self.subTest(prefix=len(prefix)):
                self.tearDown()
                self.setUp()
                self.secret_scenario({f"PUT {SECRET_PATH}": [400, "ECHO_SECRET"]}, echo_prefix=prefix)
                r = self.run_script(SECRET_SET, *SECRET_ARGS, stdin=self.secret_input())
                self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
                self.assertIn(f"1/1 PUT {SECRET_PATH} -> HTTP 400, expected 201,204: {prefix}raw <stdin secret>",
                              r.stderr)
                if not prefix:
                    self.assertIn("raw <stdin secret> | ascii <stdin secret> | utf8 <stdin secret> | go <stdin secret>",
                                  r.stderr)
                self.assertEqual(self.deletes(), [self.mints()[0][0]])
                self.assert_secret_nowhere(r)
                self.assert_no_token_in_argv_or_output(r)

    def test_a_value_ending_in_a_newline_is_scrubbed_at_the_end_of_a_response(self):
        # stdin "...\n\n" is the value "...\n" (one newline stripped). Echoed raw as the body's last bytes, it only
        # matches if the shell kept the body's trailing newline: $(...) alone would strip it and print the rest.
        self.secret_scenario({f"PUT {SECRET_PATH}": [400, "ECHO_SECRET_AT_END"]})
        r = self.run_script(SECRET_SET, *SECRET_ARGS, stdin=b"fake-secret-value-for-tests\n\n")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("stdin-secret: 28 bytes read", r.stdout)
        self.assertEqual(json.loads(self.owner_calls()[0][2]), {"data": "fake-secret-value-for-tests\n"})
        self.assertIn(f"1/1 PUT {SECRET_PATH} -> HTTP 400, expected 201,204: bad value: <stdin secret>", r.stderr)
        self.assert_secret_nowhere(r)
        self.assert_no_token_in_argv_or_output(r)

    def test_an_inherited_export_attribute_never_carries_the_secret_or_the_token(self):
        # A plain assignment keeps an export attribute the caller's environment gave a name, and allexport (from an
        # inherited SHELLOPTS) exports every assignment: either would hand the value to every child process.
        token = FIRST_TOKEN
        names = ("TOKEN", "SECRET", "SECRET_LEN", "SECRET_CFG", "RESP_BODY", "RESP_CODE", "resp")
        for label, extra, needles in (("exported names", {n: "" for n in names}, (LEAK, token)),
                                      ("allexport", {"SHELLOPTS": "allexport"}, (LEAK,))):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.secret_scenario(needles=needles)
                r = self.run_script(SECRET_SET, *SECRET_ARGS, stdin=self.secret_input(), env_extra=extra)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assert_secret_nowhere(r)
                self.assert_no_token_in_argv_or_output(r)

    @unittest.skipUnless(os.path.isdir("/proc"), "needs /proc")
    def test_the_scan_finds_this_runs_token_in_any_process_and_takes_no_other_for_it(self):
        # The fakes of test_gitea_owner_merge.py hold a fake token in their environment too, and may run at the same time.
        for title, token, found in (("another run's", "c0ffee01".ljust(40, "e"), False), ("this run's", FIRST_TOKEN, True)):
            with self.subTest(title):
                self.tearDown()
                self.setUp()
                self.secret_scenario(needles=(LEAK, FIRST_TOKEN))
                other = subprocess.Popen(["sleep", "300"], env={**os.environ, "FAKE_HEADERS": f"Authorization: token {token}"})
                try:
                    r = self.run_script(SECRET_SET, *SECRET_ARGS, stdin=self.secret_input())
                finally:
                    other.kill()
                    other.wait()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual({e for e in self.events() if e.startswith("LEAK ")},
                                 {f"LEAK {tool} proc {other.pid} environ: FAKE_HEADERS of sleep 300" for tool in ("kubectl", "curl")}
                                 if found else set())

    def test_the_token_is_scrubbed_before_the_value_and_before_the_cut(self):
        # (1) A value inside the token (here "ee") must not break the token's match; (2) a token across byte 300
        # must not leave its first characters behind. On the plain path too (renovate-onboard, no stdin-secret).
        token_start = "c0ff"  # every fake token starts with c0ffee: no other output holds this
        echo = {"PUT /repos/cchifor/relay/collaborators/renovate-bot": [400, "ECHO_TOKEN"]}
        cases = (
            ("value inside the token", SECRET_SET, SECRET_ARGS, {f"PUT {SECRET_PATH}": [400, "ECHO_TOKEN"]}, "",
             b"ee\n"),
            ("value inside the token, across the cut", SECRET_SET, SECRET_ARGS,
             {f"PUT {SECRET_PATH}": [400, "ECHO_TOKEN"]}, "X" * 230, b"ee\n"),
            ("plain call, token across the cut", RENOVATE, ("--var", "REPO=relay"), echo, "X" * 230, None),
        )
        for label, ops, args, responses, prefix, stdin in cases:
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.scenario(responses=responses, echo_prefix=prefix)
                r = self.run_script(ops, *args, stdin=stdin)
                self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
                self.assertNotIn(token_start, r.stdout + r.stderr)
                self.assertIn("<owner tok", r.stderr)
                self.assertEqual(self.deletes(), [self.mints()[0][0]])
                self.assert_no_token_in_argv_or_output(r)

    def test_an_oversized_response_to_the_secret_call_is_refused_and_the_token_deleted(self):
        # held in memory, so bounded: a 2 MiB error body must not grow the shell, and counts as a failed call
        self.secret_scenario({f"PUT {SECRET_PATH}": [400, "BIG"]})
        r = self.run_script(SECRET_SET, *SECRET_ARGS, stdin=self.secret_input())
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("the response is over 1048576 bytes", r.stderr)
        self.assertIn(f"1/1 PUT {SECRET_PATH} -> HTTP 000", r.stderr)
        self.assertNotIn("B" * 400, r.stdout + r.stderr)
        self.assertEqual(self.deletes(), [self.mints()[0][0]])
        self.assertIn("next use -> HTTP 401", r.stdout)
        self.assert_secret_nowhere(r)

    def test_a_stalled_or_failed_secret_call_ends_and_the_token_is_deleted(self):
        for answer in ("STALL", "EXIT7"):
            with self.subTest(answer):
                self.tearDown()
                self.setUp()
                self.secret_scenario({f"PUT {SECRET_PATH}": [answer, ""]})
                r = self.run_script(SECRET_SET, *SECRET_ARGS, stdin=self.secret_input())
                self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
                self.assertFalse([e for e in self.events() if e.startswith("UNBOUNDED ")], "a call without --max-time")
                self.assertIn(f"1/1 PUT {SECRET_PATH} -> HTTP 000", r.stderr)
                self.assertEqual(self.deletes(), [self.mints()[0][0]])
                self.assertIn("next use -> HTTP 401", r.stdout)
                self.assert_secret_nowhere(r)
                self.assert_no_token_in_argv_or_output(r)

    def test_the_config_line_round_trips_through_the_real_curl(self):
        # The fakes parse curl's config syntax as this file reads it; this proves the REAL curl reads the line the
        # same way. No script run, no forge: the helper from the script, the real curl, a server on 127.0.0.1.
        real = shutil.which("curl")  # this process's PATH: the real curl (the fakes are only on the script's)
        if not real:
            self.skipTest("no curl")
        with open(SCRIPT, encoding="utf-8") as f:
            helper = re.search(r"^cat > \"\$WORK/secret\.py\" <<'PY'\n(.*?)^PY$", f.read(), re.M | re.S).group(1)
        hp = os.path.join(self.tmp, "secret.py")
        with open(hp, "w", encoding="utf-8", newline="\n") as f:
            f.write(helper)
        got = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_PUT(self):
                n = int(self.headers.get("Content-Length", "0"))
                got.append((self.headers.get("Authorization"), self.headers.get("Content-Type"), self.rfile.read(n)))
                body = b"line 1\nends in digits 123" if len(got) % 2 else b""
                self.send_response(400 if body else 201)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        token = "c0ffee".ljust(40, "e")  # a fake, for the local server only
        try:
            # FAKE_SECRET; 64 KiB of plain characters; and escape-heavy values just under the 100000-byte config line
            # (each character becomes an escape of 4 to 7 bytes), the longest line curl before 8.2.0 still reads
            for value in (FAKE_SECRET, "a" * 65536, "\u00fc" * 14000, "\\" * 24000, '"' * 24000, "\x01" * 14000):
                with self.subTest(value=value[:12], size=len(value.encode("utf-8"))):
                    cfg = subprocess.run([sys.executable, hp, "config"], input=value.encode("utf-8"),
                                         capture_output=True, check=True, timeout=60).stdout
                    stdin = b'header = "Authorization: token ' + token.encode() + b'"\n' + cfg
                    r = subprocess.run([real, "-q", "--noproxy", "*", "--max-time", "30", "-sS", "-w", "\\n%{http_code}",
                                        "-X", "PUT", "-H", "Content-Type: application/json", "-K", "-",
                                        f"http://127.0.0.1:{srv.server_port}/api/v1/x"],
                                       input=stdin, capture_output=True, env=env, timeout=60)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    auth, ctype, body = got[-1]
                    self.assertEqual(auth, "token " + token)
                    self.assertEqual(ctype, "application/json")
                    self.assertEqual(json.loads(body), {"data": value})
                    # what the script parses: the body, then the status after the LAST newline
                    want = b"line 1\nends in digits 123\n400" if len(got) % 2 else b"\n201"
                    self.assertEqual(r.stdout, want)
        finally:
            srv.shutdown()
            srv.server_close()

    # -- the host tier's release tag, and the way back from its rule -------------------------------------------
    TAG_PATH = "/repos/cchifor/ailab/tags/relay-agent-host-3"
    TAG_COMMIT = "89abcdef0123456789abcdef0123456789abcdef"

    def host_tag(self, before=(404, ""), create=(201, ""), after=(200, "")):
        self.scenario(responses={f"GET {self.TAG_PATH}": [list(before), list(after)],
                                 "POST /repos/cchifor/ailab/tags": list(create)})
        return self.run_script(HOST_TAG, "--var", "N=3", "--var", "COMMIT=" + self.TAG_COMMIT)

    def test_the_host_tag_is_created_once_on_the_named_commit(self):
        r = self.host_tag()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.owner_calls()
        self.assertEqual([(m, p) for m, p, _ in calls],
                         [("GET", self.TAG_PATH), ("POST", "/repos/cchifor/ailab/tags"), ("GET", self.TAG_PATH)])
        self.assertEqual(json.loads(calls[1][2]), {"tag_name": "relay-agent-host-3", "target": self.TAG_COMMIT})
        self.assertEqual([s for _, s in self.mints()], ["write:repository"])
        self.assertEqual(self.deletes(), [self.mints()[0][0]])
        self.assert_no_token_in_argv_or_output(r)

    def test_the_host_tag_stops_where_the_forge_answers_otherwise(self):
        for label, answers, methods in (("exists already", {"before": (200, "")}, ["GET"]),
                                        ("refused", {"create": (422, {"message": "no"})}, ["GET", "POST"]),
                                        ("not there afterwards", {"after": (404, "")}, ["GET", "POST", "GET"])):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                r = self.host_tag(**answers)
                self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
                self.assertEqual([m for m, _, _ in self.owner_calls()], methods)
                self.assertEqual(self.deletes(), [self.mints()[0][0]])

    def test_the_host_tag_dry_run_calls_nothing_and_needs_both_values(self):
        r = self.run_script(HOST_TAG, "--var", "N=3", "--var", "COMMIT=" + self.TAG_COMMIT, execute=False)
        self.assertIn(f"1. GET {self.TAG_PATH}  no body  expect 404", r.stdout)
        self.assertIn("body relay-agent-host-tag.json {tag_name, target}  expect 201", r.stdout)
        self.assertIn(self.TAG_COMMIT, r.stdout, "the owner sees the commit")
        self.assert_nothing_called(r, code=0)
        for args in (("--var", "N=3"), ("--var", "COMMIT=" + self.TAG_COMMIT)):
            with self.subTest(args=args):
                self.assert_nothing_called(self.run_script(HOST_TAG, *args))

    def test_the_tag_rule_is_taken_away_by_its_id_and_checked(self):
        path = "/repos/cchifor/ailab/tag_protections/7"
        for label, answers, code, methods in (
                ("there", [[200, ""], [404, ""]], 0, ["GET", "DELETE", "GET"]),
                ("no such rule", [[404, ""]], 4, ["GET"]),
                ("still there", [[200, ""]], 4, ["GET", "DELETE", "GET"])):
            with self.subTest(label):
                self.tearDown()
                self.setUp()
                self.scenario(responses={f"GET {path}": answers, f"DELETE {path}": [204, ""]})
                r = self.run_script(HOST_TAG_RULE_BACK, "--var", "ID=7")
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertEqual([(m, p) for m, p, _ in self.owner_calls()], [(m, path) for m in methods])
        r = self.run_script(HOST_TAG_RULE_BACK, "--var", "ID=7", execute=False)
        self.assertIn(f"2. DELETE {path}  no body  expect 204", r.stdout)

    # -- bad input: exit 2 before any kubectl or curl call --------------------------------------------------
    def test_bad_input_exits_2_before_any_call(self):
        ok_scopes = "# scopes: write:repository\n"
        cases = [
            # (label, ops text, bodies, args, expected message)
            ("unknown method", ok_scopes + "FETCH /repos/cchifor/x - 200\n", {}, [], "method 'FETCH'"),
            ("lower-case method", ok_scopes + "put /repos/cchifor/x - 200\n", {}, [], "method 'put'"),
            ("path with //", ok_scopes + "GET /repos//cchifor/x - 200\n", {}, [], "is not an API path"),
            ("path with ..", ok_scopes + "GET /repos/cchifor/../admin - 200\n", {}, [], "is not an API path"),
            ("path with a host", ok_scopes + "GET https://evil.example/api/v1/user - 200\n", {}, [],
             "is not an API path"),
            ("protocol-relative path", ok_scopes + "GET //evil.example/user - 200\n", {}, [], "is not an API path"),
            ("relative path", ok_scopes + "GET repos/cchifor/x - 200\n", {}, [], "is not an API path"),
            ("shell in path", ok_scopes + "GET /repos/cchifor/x;id - 200\n", {}, [], "is not an API path"),
            (".. after substitution", ok_scopes + "GET /repos/cchifor/${X}/x - 200\n", {}, ["--var", "X=.."],
             "is not an API path"),
            ("unreplaced placeholder in path", ok_scopes + "GET /repos/cchifor/${X} - 200\n", {}, [],
             "${X} has no --var X=VALUE"),
            ("unreplaced placeholder in body", ok_scopes + "PATCH /repos/cchifor/x b.json 200\n",
             {"b.json": '{"description": "${X}"}'}, [], "${X} has no --var X=VALUE"),
            ("malformed placeholder", ok_scopes + "GET /repos/cchifor/${1} - 200\n", {}, [], "malformed placeholder"),
            ("var value with a slash", ok_scopes + "GET /repos/cchifor/${X} - 200\n", {}, ["--var", "X=a/b"],
             "--var X: the value must match"),
            ("var value with a space", ok_scopes + "GET /repos/cchifor/${X} - 200\n", {}, ["--var", "X=a b"],
             "--var X: the value must match"),
            ("var value with shell", ok_scopes + "GET /repos/cchifor/${X} - 200\n", {}, ["--var", "X=$(id)"],
             "--var X: the value must match"),
            ("var value with a quote", ok_scopes + "PATCH /repos/cchifor/x b.json 200\n",
             {"b.json": '{"description": "${X}"}'}, ["--var", 'X=a"b'], "--var X: the value must match"),
            ("empty var value", ok_scopes + "GET /repos/cchifor/${X} - 200\n", {}, ["--var", "X="],
             "--var X: the value must match"),
            ("var without =", ok_scopes + "GET /repos/cchifor/x - 200\n", {}, ["--var", "X"], "give NAME=VALUE"),
            ("bad var name", ok_scopes + "GET /repos/cchifor/x - 200\n", {}, ["--var", "1X=a"], "give NAME=VALUE"),
            ("var given twice", ok_scopes + "GET /repos/cchifor/${X} - 200\n", {}, ["--var", "X=a", "--var", "X=b"],
             "--var X is given twice"),
            ("unused var", ok_scopes + "GET /repos/cchifor/x - 200\n", {}, ["--var", "X=a"],
             "--var X is not used by t.ops"),
            ("no scopes line", "GET /repos/cchifor/x - 200\n", {}, [], "no '# scopes: ...' line"),
            ("scopes line after an operation", "GET /repos/cchifor/x - 200\n" + ok_scopes, {}, [],
             "the scopes line must come before the first operation"),
            ("two scopes lines", ok_scopes + ok_scopes + "GET /repos/cchifor/x - 200\n", {}, [],
             "a second scopes line"),
            ("empty scopes", "# scopes:\nGET /repos/cchifor/x - 200\n", {}, [], "unknown scope ''"),
            ("unknown scope", "# scopes: write:everything\nGET /repos/cchifor/x - 200\n", {}, [],
             "unknown scope 'write:everything'"),
            ("scope all", "# scopes: all\nGET /repos/cchifor/x - 200\n", {}, [], "scope 'all' is refused"),
            ("duplicate scope", "# scopes: write:repository,write:repository\nGET /repos/cchifor/x - 200\n", {}, [],
             "listed twice"),
            ("read next to write", "# scopes: read:repository,write:repository\nGET /repos/cchifor/x - 200\n", {},
             [], "read:repository is redundant next to write:repository"),
            ("invalid JSON body", ok_scopes + "PATCH /repos/cchifor/x b.json 200\n", {"b.json": '{"a": }'}, [],
             "is not valid JSON"),
            ("NaN in body", ok_scopes + "PATCH /repos/cchifor/x b.json 200\n", {"b.json": '{"a": NaN}'}, [],
             "is not valid JSON"),
            ("JSON broken by substitution", ok_scopes + "PATCH /repos/cchifor/x b.json 200\n",
             {"b.json": '{"a": ${X}}'}, ["--var", "X=abc"], "is not valid JSON after the substitution"),
            ("missing body file", ok_scopes + "PATCH /repos/cchifor/x nope.json 200\n", {}, [],
             "cannot read body file nope.json"),
            ("body outside the ops dir", ok_scopes + "PATCH /repos/cchifor/x ../b.json 200\n", {}, [],
             "must be a path relative to the ops file's directory"),
            ("absolute body path", ok_scopes + "PATCH /repos/cchifor/x /etc/passwd 200\n", {}, [],
             "must be a path relative to the ops file's directory"),
            ("bad expected code", ok_scopes + "GET /repos/cchifor/x - 20x\n", {}, [], "expected codes '20x'"),
            ("out-of-range expected code", ok_scopes + "GET /repos/cchifor/x - 600\n", {}, [],
             "expected codes '600'"),
            ("expected codes not comma separated", ok_scopes + "GET /repos/cchifor/x - 200;201\n", {}, [],
             "expected codes '200;201'"),
            ("too few fields", ok_scopes + "GET /repos/cchifor/x 200\n", {}, [], "got 3 field(s)"),
            ("trailing comment", ok_scopes + "GET /repos/cchifor/x - 200 # why\n", {}, [], "got 6 field(s)"),
            ("no operations", ok_scopes, {}, [], "no operations"),
            # an allow line: the only values a --var may have
            ("value not allowed", ok_scopes + "# allow: X=a,b\nGET /repos/cchifor/${X} - 200\n", {}, ["--var", "X=c"],
             "--var X: 'c' is not one of the values t.ops allows (a, b)"),
            ("allowed value missing", ok_scopes + "# allow: X=a,b\nGET /repos/cchifor/${X} - 200\n", {}, [],
             "${X} has no --var X=VALUE"),
            ("allow line for another name", ok_scopes + "# allow: Y=a,b\nGET /repos/cchifor/${X} - 200\n", {},
             ["--var", "X=c"], "the allow line for Y restricts nothing: no operation uses ${Y}"),
            ("allow line after an operation", ok_scopes + "GET /repos/cchifor/${X} - 200\n# allow: X=a\n", {},
             ["--var", "X=a"], "the allow line must come before the first operation"),
            ("two allow lines for one name", ok_scopes + "# allow: X=a\n# allow: X=c\nGET /repos/cchifor/${X} - 200\n", {},
             ["--var", "X=a"], "a second allow line for X"),
            ("empty allow line", ok_scopes + "# allow:\nGET /repos/cchifor/${X} - 200\n", {}, ["--var", "X=a"],
             "want '# allow: NAME=VALUE[,VALUE...]'"),
            ("allow line without values", ok_scopes + "# allow: X=\nGET /repos/cchifor/${X} - 200\n", {}, ["--var", "X=a"],
             "want '# allow: NAME=VALUE[,VALUE...]'"),
            # stdin holds ONE value, so ONE stdin-secret line, and only on a call that sends a body
            ("two stdin-secret lines", ok_scopes + "PUT /repos/cchifor/x/actions/secrets/A stdin-secret 201,204\n"
             "PUT /repos/cchifor/x/actions/secrets/B stdin-secret 201,204\n", {}, [],
             "t.ops:3: a second stdin-secret line: an ops file reads ONE value from stdin"),
            ("stdin-secret on a GET", ok_scopes + "GET /repos/cchifor/x stdin-secret 200\n", {}, [],
             "stdin-secret sends a body: use it with PUT, POST or PATCH, not GET"),
            ("stdin-secret on a DELETE", ok_scopes + "DELETE /repos/cchifor/x stdin-secret 204\n", {}, [],
             "stdin-secret sends a body: use it with PUT, POST or PATCH, not DELETE"),
        ]
        for label, text, bodies, args, message in cases:
            with self.subTest(label):
                for f in ("argv.curl", "argv.kubectl", "events"):  # one failing case must not fail the rest
                    open(os.path.join(self.dir, f), "w").close()
                ops = self.ops_file(text, bodies=bodies)
                r = self.run_script(ops, *args)  # with --execute: refused all the same
                self.assert_nothing_called(r)
                self.assertIn(message, r.stderr)
                self.assertIn("nothing called", r.stderr)
                for rel in bodies:
                    os.remove(os.path.join(self.ops, *rel.split("/")))

    def test_bad_arguments_exit_2_before_any_call(self):
        ops = self.ops_file("# scopes: write:repository\nGET /repos/cchifor/x - 200\n")
        for args in ((ops, "--dry-run"),            # --execute is appended: the two exclude each other
                     (ops, "--force"),
                     (ops, ops),
                     (os.path.join(self.ops, "missing.ops"),)):
            with self.subTest(args=args[1:] or args):
                r = self.run_script(*args)
                self.assert_nothing_called(r)
        # --var without a value: the PARSER refuses it, last on the line or followed by another option (which it
        # must not swallow as the value). Built by hand, without the appended --execute, so this is that branch.
        for args in ((ops, "--var"), (ops, "--var", "--execute"), (ops, "--var", "--dry-run")):
            with self.subTest(args=args[1:]):
                for f in ("argv.curl", "argv.kubectl", "events"):
                    open(os.path.join(self.dir, f), "w").close()
                r = self.run_script(*args, execute=False)
                self.assert_nothing_called(r)
                self.assertIn("--var needs NAME=VALUE", r.stderr)
        r = subprocess.run([BASH, SCRIPT, "--execute"], capture_output=True, text=True, env=self.env(),
                           cwd=self.cwd, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("usage:", r.stderr)
        self.assertEqual(self.read("argv.kubectl"), [])

    def test_an_ops_file_name_that_cannot_name_a_token_is_refused(self):
        ops = self.ops_file("# scopes: write:repository\nGET /repos/cchifor/x - 200\n", name="bad name.ops")
        r = self.run_script(ops)
        self.assert_nothing_called(r)
        self.assertIn("it names the token", r.stderr)


if __name__ == "__main__":
    unittest.main()
