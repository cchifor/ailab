#!/usr/bin/env bash
# run-qwen-agent.sh: run one coding agent (Pi, or Codex) on a model of the LLM router, with deadlines.
#
#   run-qwen-agent.sh -C <worktree> (-p "<brief>" | -f <brief-file>) [-k <router-key-file>] [-o <outdir>] [-r]
#
# Steps: take a slot (QWEN_SLOTS) -> probe the router (1 token, queue-aware) -> render Pi's models.json and
# settings.json in a private agent dir -> run the harness in <worktree> with the brief on stdin -> watch it: kill it at
# the total deadline, or when neither the worktree nor Pi's session changed for the no-progress deadline.
# Outputs in <outdir>: answer.txt (Pi's stdout / codex's last message), transcript.log (probe lines + harness stderr),
# outcome.txt, session/ (Pi's session dir). The one outcome line is printed on stdout (QWEN_OUTCOME_TO=stderr: stderr).
#
# -r (or QWEN_READONLY=1): read-only. Pi gets `--tools read,grep,find,ls` (an allowlist); codex gets `-s read-only`.
#   The no-progress deadline is off (only the session grows).
#
# Exit codes: 0 ok | 10 unavailable (503/5xx, CAPACITY_UNAVAILABLE, connection error, probe timeout, 429 after one retry,
#   or busy: no free slot) | 11 no-progress | 12 deadline | 13 harness failed (an error, or the final answer stopped at
#   the output limit) | 14 misconfigured (probe got 400/401/403/404, the key is missing or empty, the key command failed,
#   the key self-check failed) | 130 interrupted | 2 usage (also: a nested agent, QWEN_AGENT_DEPTH already set).
# The key is never printed or copied. Pi gets a COMMAND that reads it: `!cat '<key file>'`, or `!$QWEN_KEY_CMD`.
# Env (defaults): QWEN_HARNESS (pi|codex), QWEN_CODEX_PROFILE ($QWEN_MODEL), QWEN_MODEL (qwen3.8-27b),
#   QWEN_ROUTER_URL (https://router.chifor.me/v1), QWEN_ROUTER_KEY_FILE, QWEN_KEY_CMD, QWEN_TOTAL_DEADLINE_S (2700),
#   QWEN_NOPROGRESS_S (900; 0 = off), QWEN_POLL_S (10), QWEN_PROBE_TIMEOUT_S (100: above the router queue's 80 s),
#   QWEN_OUTPUT_TOKEN_MAX (49152), QWEN_SKIP_PROBE (0), QWEN_READONLY (0), QWEN_CONFINE (auto|bwrap|required|none),
#   QWEN_OUTCOME_TO (stdout|stderr), QWEN_SLOTS (0 = unlimited), QWEN_SLOT_DIR, QWEN_AGENT_DEPTH, PI_BIN (pi), CODEX_BIN (codex).
# Pi: @earendil-works/pi-coding-agent 1.8.0, pinned. NOT the deprecated @mariozechner package: it caps output at 32000.
set -uo pipefail

# Recursion guard: an agent that runs this recipe again would stack agents on the router. The child gets it below.
if [ -n "${QWEN_AGENT_DEPTH+x}" ]; then echo "run-qwen-agent.sh: nested qwen agent refused (QWEN_AGENT_DEPTH is set)" >&2; exit 2; fi

HERE="$(cd "$(dirname "$0")" && pwd)"
TEMPLATE="${QWEN_TEMPLATE:-$HERE/pi-models.json.template}"
SETTINGS="${QWEN_SETTINGS:-$HERE/pi-settings.json}"
URL="${QWEN_ROUTER_URL:-https://router.chifor.me/v1}"
MODEL="${QWEN_MODEL:-qwen3.8-27b}"
HARNESS="${QWEN_HARNESS:-pi}"
PROFILE="${QWEN_CODEX_PROFILE:-$MODEL}"
TOTAL="${QWEN_TOTAL_DEADLINE_S:-2700}"
NOPROG="${QWEN_NOPROGRESS_S:-900}"
POLL="${QWEN_POLL_S:-10}"
PROBE_T="${QWEN_PROBE_TIMEOUT_S:-100}"
PI="${PI_BIN:-pi}"
CODEX="${CODEX_BIN:-codex}"
CONFINE="${QWEN_CONFINE:-auto}"
OUTCOME_TO="${QWEN_OUTCOME_TO:-stdout}"
SLOTS="${QWEN_SLOTS:-0}"
readonly_mode="${QWEN_READONLY:-0}"
key="${QWEN_ROUTER_KEY_FILE:-}"; dir=""; brief=""; out=""

usage() { echo 'usage: run-qwen-agent.sh -C <worktree> (-p "<brief>" | -f <file>) [-k <key-file>] [-o <outdir>] [-r]' >&2; exit 2; }
while getopts "C:p:f:k:o:r" o; do
  case "$o" in
    C) dir=$OPTARG ;; p) brief=$OPTARG ;; f) brief=$(cat "$OPTARG") || exit 2 ;;
    k) key=$OPTARG ;; o) out=$OPTARG ;; r) readonly_mode=1 ;; *) usage ;;
  esac
done
[ -d "$dir" ] && [ -n "$brief" ] || usage
case "$HARNESS" in pi|codex) ;; *) echo "QWEN_HARNESS must be pi or codex, got '$HARNESS'" >&2; exit 2 ;; esac
case "$CONFINE" in auto|bwrap|required|none) ;; *) echo "QWEN_CONFINE must be auto, bwrap, required or none, got '$CONFINE'" >&2; exit 2 ;; esac
case "$OUTCOME_TO" in stdout|stderr) ;; *) echo "QWEN_OUTCOME_TO must be stdout or stderr, got '$OUTCOME_TO'" >&2; exit 2 ;; esac
for v in "$TOTAL" "$NOPROG" "$POLL" "$PROBE_T" "$SLOTS"; do
  case "$v" in ''|*[!0-9]*) echo "QWEN_* numbers must be whole numbers, got '$v'" >&2; exit 2 ;; esac
done
[ "$readonly_mode" = 1 ] && NOPROG=0   # a read-only agent writes nothing: only its session grows
# Absolute paths now, before any cd: the key and the output dir may be given relative to the caller.
dir=$(cd "$dir" && pwd)
# Paths handed to Pi (node.exe on Windows). Under Git Bash/MSYS `pwd` gives /c/Users/... and mktemp /tmp/...; Pi
# converts /c/... in its file tools but not /tmp/..., and Git Bash converts argv only when MSYS_NO_PATHCONV is unset.
# So give Pi the C:/Users/... form explicitly. Bash itself keeps using the POSIX paths.
native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s\n' "$1"; fi; }
tmproot="${TMPDIR:-/tmp}"
[ -n "$out" ] || out=$(mktemp -d "$tmproot/qwen-subagent-XXXXXX")
mkdir -p "$out" || exit 2
out=$(cd "$out" && pwd)
cfgdir=$(mktemp -d "$tmproot/qwen-cfg-XXXXXX") || exit 2
chmod 700 "$cfgdir"
rm -f "$out/answer.txt"
pid=""

# "pid ppid" pairs of all processes: /proc/<pid>/ppid on Git Bash, else ps (Linux, macOS).
proc_pairs() {
  local p
  if [ -r "/proc/$$/ppid" ]; then
    for p in /proc/[0-9]*; do [ -r "$p/ppid" ] && echo "${p#/proc/} $(cat "$p/ppid" 2>/dev/null)"; done
  else
    ps -A -o pid=,ppid= 2>/dev/null
  fi
}
descendants() { # all descendants of pid $1, one level at a time
  local all frontier=$1 next found="" p q
  all=$(proc_pairs)
  while [ -n "$frontier" ]; do
    next=""
    for p in $frontier; do
      for q in $(echo "$all" | awk -v p="$p" '$2 == p { print $1 }'); do next="$next $q"; found="$found $q"; done
    done
    frontier=$next
  done
  echo "$found"
}
kill_tree() { # the agent, its process group (when setsid made one) and every descendant
  local kids; kids=$(descendants "$pid")
  kill -TERM -- "-$pid" 2>/dev/null
  # shellcheck disable=SC2086
  kill -TERM $kids "$pid" 2>/dev/null
  if [ -r "/proc/$pid/winpid" ]; then taskkill //F //T //PID "$(cat "/proc/$pid/winpid")" >/dev/null 2>&1; fi
  sleep 1
  kill -KILL -- "-$pid" 2>/dev/null
  # shellcheck disable=SC2086
  kill -KILL $kids "$pid" 2>/dev/null
}
# The probe's header file holds the key: it goes on EVERY exit path (the trap), and right after the probe.
cleanup() { rm -f "$cfgdir/hdr"; rm -rf "$cfgdir"; }
on_signal() { [ -n "$pid" ] && kill_tree; echo "outcome=interrupted exit=130" > "$out/outcome.txt"; exit 130; }
trap cleanup EXIT
trap on_signal INT TERM HUP QUIT   # HUP: a backgrounded wrapper usually dies of it when its session goes

finish() { # <outcome> <exit code>
  local line="outcome=$1 exit=$2 model=$MODEL worktree=$dir transcript=$out/transcript.log answer=$out/answer.txt session=$out/session"
  echo "$line" > "$out/outcome.txt"
  if [ "$OUTCOME_TO" = stderr ]; then echo "$line" >&2; else echo "$line"; fi
  exit "$2"
}

subst() { # <string> <literal> <replacement>: every occurrence of <literal> replaced, left to right
  local rest=$1 res=""
  while :; do
    case "$rest" in
      *"$2"*) res="$res${rest%%"$2"*}$3"; rest=${rest#*"$2"} ;;
      *) printf '%s' "$res$rest"; return ;;
    esac
  done
}
sq="'" bs='\' dq='"'
json_esc() { local s; s=$(subst "$1" "$bs" "$bs$bs"); subst "$s" "$dq" "$bs$dq"; }

# 1. The key source. QWEN_KEY_CMD (a command that prints the key) wins; else the key file. The key is never printed.
#    Missing, empty, failing: misconfigured (14), not a usage error.
keyval=""
if [ -n "${QWEN_KEY_CMD:-}" ]; then
  kcs="!$QWEN_KEY_CMD"   # the command Pi runs, before JSON escaping
  keyval=$(sh -c "$QWEN_KEY_CMD" 2>/dev/null); krc=$?
  if [ "$krc" != 0 ] || [ -z "$keyval" ]; then
    echo "key command check failed: QWEN_KEY_CMD exited $krc or printed nothing" >> "$out/transcript.log"
    finish misconfigured 14
  fi
  keyval=$(printf '%s' "$keyval" | tr -d '\r\n')
else
  if [ -z "$key" ] || [ ! -s "$key" ]; then
    echo "no router key: no QWEN_KEY_CMD, and the key file '${key:-<none>}' is missing or empty" >> "$out/transcript.log"
    finish misconfigured 14
  fi
  key="$(cd "$(dirname "$key")" && pwd)/$(basename "$key")"
  nkey=$(native "$key")
  kcs="!cat '$(subst "$nkey" "$sq" "$sq$bs$sq$sq")'"   # POSIX single-quote escaping
  # Self-check: the command must print exactly the key. Neither value is printed. A mismatch, or a key file the shell
  # cannot read, is a setup problem: exit 14.
  if [ "$(sh -c "${kcs#!}" 2>/dev/null)" != "$(cat "$key")" ]; then
    echo "key command check failed: the rendered command does not read the key file (path: $nkey)" >> "$out/transcript.log"
    finish misconfigured 14
  fi
  keyval=$(tr -d '\r\n' < "$key")
  [ -n "$keyval" ] || { echo "no router key: the key file is only whitespace" >> "$out/transcript.log"; finish misconfigured 14; }
fi

# 2. Slots: at most QWEN_SLOTS agents at once on this machine, one flock each, held by this process and its agent
#    (fd 9) until they end. No free slot -> busy (10): a hand-off, not a wait. Without flock: warn, run unlimited.
if [ "$SLOTS" -gt 0 ]; then
  if command -v flock >/dev/null 2>&1; then
    slotdir="${QWEN_SLOT_DIR:-${XDG_STATE_HOME:-${HOME:-/tmp}/.local/state}/qwen-agent/slots}"
    mkdir -p "$slotdir" || exit 2
    got=0
    for i in $(seq 1 "$SLOTS"); do
      exec 9>"$slotdir/slot-$i"
      if flock -n 9; then got=1; break; fi
      exec 9>&-
    done
    if [ "$got" = 0 ]; then echo "busy: all $SLOTS slots in $slotdir are taken" >> "$out/transcript.log"; finish busy 10; fi
  else
    echo "run-qwen-agent.sh: QWEN_SLOTS=$SLOTS but no flock here; running without a slot limit" >&2
  fi
fi

# 3. availability probe: one token, queue-aware. The router queues a request up to 80 s when the pool is busy, so the
#    probe waits 100 s. One 429 is retried once after Retry-After (default 2 s, at most 30 s). 5xx, CAPACITY_UNAVAILABLE, a
#    connection error, a timeout or a second 429 -> unavailable. Any other non-200 (400/401/403/404...) -> misconfigured.
probe_once() { # sets $code; the body is in $cfgdir/probe.json, the response headers in $cfgdir/probe.hdrs
  printf 'Authorization: Bearer %s\n' "$keyval" > "$cfgdir/hdr"   # a header file keeps it off argv
  code=$(curl -sS -m "$PROBE_T" -D "$cfgdir/probe.hdrs" -o "$cfgdir/probe.json" -w '%{http_code}' -H "@$cfgdir/hdr" \
    -H 'Content-Type: application/json' \
    -d "{\"model\":\"$(json_esc "$MODEL")\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"ping\"}]}" \
    "$URL/chat/completions" 2>>"$out/transcript.log") || code=000
  rm -f "$cfgdir/hdr"
  {
    echo "probe: HTTP $code"
    head -c 2000 "$cfgdir/probe.json" 2>/dev/null; echo   # the response body; the key and headers are never logged
  } >> "$out/transcript.log"
}
if [ "${QWEN_SKIP_PROBE:-0}" != 1 ]; then
  probe_once
  if [ "$code" = 429 ]; then
    ra=$(awk -F': *' 'tolower($1) == "retry-after" { gsub(/[^0-9]/, "", $2); print $2; exit }' "$cfgdir/probe.hdrs" 2>/dev/null)
    case "$ra" in ''|*[!0-9]*) ra=2 ;; esac
    [ "$ra" -gt 30 ] && ra=30
    echo "probe: 429, retrying once after ${ra}s" >> "$out/transcript.log"
    sleep "$ra" & wait $!
    probe_once
  fi
  if [ "$code" = 000 ] || [ "$code" = 429 ] || [ "${code#5}" != "$code" ] || grep -q CAPACITY_UNAVAILABLE "$cfgdir/probe.json" 2>/dev/null; then
    finish unavailable 10
  fi
  [ "$code" = 200 ] || finish misconfigured 14
  rm -f "$cfgdir/hdr" "$cfgdir/probe.json" "$cfgdir/probe.hdrs"
fi

# 4. Pi's agent dir = $cfgdir: models.json from the template (model id, base URL and key command filled in) and
#    settings.json (the compaction override keyed by the model). JSON-escaped with subst: not ${var//pat/repl}, whose
#    quoting rules differ between bash 3.2, 5.1 and 5.2, and not sed/awk, where & and \ are special.
tpl=$(cat "$TEMPLATE") || exit 2
settings=$(cat "$SETTINGS") || exit 2
kc=$(json_esc "$kcs")
tpl=$(subst "$tpl" __MODEL_ID__ "$(json_esc "$MODEL")"); tpl=$(subst "$tpl" __BASE_URL__ "$(json_esc "$URL")")
settings=$(subst "$settings" __MODEL_ID__ "$(json_esc "$MODEL")")
tpl="${tpl%%__ROUTER_KEY_CMD__*}$kc${tpl#*__ROUTER_KEY_CMD__}"
cap="${QWEN_OUTPUT_TOKEN_MAX:-49152}"
case "$cap" in ''|*[!0-9]*) echo "QWEN_OUTPUT_TOKEN_MAX must be a whole number, got '$cap'" >&2; exit 2 ;; esac
[ "$cap" -ge 1024 ] && [ "$cap" -le 131072 ] || { echo "QWEN_OUTPUT_TOKEN_MAX must be 1024..131072, got $cap" >&2; exit 2; }
if [ "$cap" != 49152 ]; then
  tpl=$(subst "$tpl" '"maxTokens": 49152' "\"maxTokens\": $cap")
  # Pi 1.8.0 clamps max_tokens to window - input - max(4096, 15% of input). Compaction must fire before that clamp
  # drops below the cap: input <= (262144 - cap) / 1.15, so reserve >= 262144 - that, rounded up to 1024.
  # (For 49152 this gives the 77824 in pi-settings.json.)
  reserve=$(( 262144 - (262144 - cap) * 100 / 115 )); reserve=$(( (reserve + 1023) / 1024 * 1024 ))
  settings=$(subst "$settings" '"reserveTokens": 77824' "\"reserveTokens\": $reserve")
fi
printf '%s\n' "$tpl" > "$cfgdir/models.json" && printf '%s\n' "$settings" > "$cfgdir/settings.json" || exit 2
# The brief goes in on stdin: off argv, and clear of Windows' 32k command-line limit.
printf '%s' "$brief" > "$cfgdir/brief.md" || exit 2

# 5. The harness, in <worktree>, in its own process group where setsid exists; stdout -> answer.txt, stderr -> transcript.
marker="$cfgdir/marker"; : > "$marker"
cd "$dir" || exit 2
export QWEN_AGENT_DEPTH=1
# Backstop that outlives this script (SIGKILL): coreutils timeout ends the agent at the total deadline + 5 s
# (the watcher below normally fires first). Without timeout (stock macOS) only the watcher enforces it.
guard=(); command -v timeout >/dev/null 2>&1 && guard=(timeout -k 60 "$((TOTAL + 5))")
launch=(); command -v setsid >/dev/null 2>&1 && launch=(setsid)
parent_sandboxed=0
if [ -n "${CODEX_TOOL_CALL_ID:-}" ] && [ ! -w "${HOME:-/nonexistent}/.codex" ]; then parent_sandboxed=1; fi

if [ "$HARNESS" = codex ]; then
  # Ported from the dev-worker local-agent shim: a private CODEX_HOME seeded with copies of the user's config.toml, the
  # model's profile and AGENTS.md (a nested Codex cannot start on the read-only ~/.codex of a Codex sandbox); it lives
  # in $cfgdir, so it is deleted when the run ends. Codex keeps its own sandbox: read-only here, else workspace-write,
  # or none ONLY inside a Codex tool call whose sandbox demonstrably confines it (~/.codex read-only there).
  if [ ! -f "${HOME:-/nonexistent}/.codex/$PROFILE.config.toml" ]; then
    echo "no codex profile ${HOME:-}/.codex/$PROFILE.config.toml" >> "$out/transcript.log"; finish misconfigured 14
  fi
  mkdir "$cfgdir/codex-home" || exit 2   # $cfgdir is already 0700
  for f in config.toml "$PROFILE.config.toml" AGENTS.md; do
    if [ -f "$HOME/.codex/$f" ]; then cp "$HOME/.codex/$f" "$cfgdir/codex-home/$f" || exit 2; fi
  done
  # Inside a sandboxed Codex parent a nested Codex sandbox cannot start (read-only too), so the parent's sandbox applies
  # there, read-only included; the transcript says so.
  if [ "$parent_sandboxed" = 1 ]; then
    sandbox=(--dangerously-bypass-approvals-and-sandbox)
    [ "$readonly_mode" = 1 ] && echo "read-only: not enforced by a nested sandbox inside a sandboxed Codex parent; the parent's sandbox applies" >> "$out/transcript.log"
  elif [ "$readonly_mode" = 1 ]; then sandbox=(-s read-only)
  else sandbox=(-s workspace-write); fi
  CODEX_HOME="$cfgdir/codex-home" ${launch[@]+"${launch[@]}"} ${guard[@]+"${guard[@]}"} \
    "$CODEX" exec -p "$PROFILE" --skip-git-repo-check -C "$(native "$dir")" "${sandbox[@]}" \
    --output-last-message "$(native "$out/answer.txt")" - < "$cfgdir/brief.md" >> "$out/transcript.log" 2>&1 &
  pid=$!
else
  # Pi in print mode, hermetic: no network but the router (--offline), and no user or project extensions, skills, prompt
  # templates, MCP or project-local settings. The repo's AGENTS.md/CLAUDE.md still load, as context.
  pi_args=(-p --offline --no-approve --no-extensions --no-skills --no-prompt-templates --no-mcp
    --agent-dir "$(native "$cfgdir")" --session-dir "$(native "$out/session")" --provider router --model "$MODEL")
  [ "$readonly_mode" = 1 ] && pi_args+=(--tools "read,grep,find,ls")
  # Confinement: Pi has no sandbox of its own. bwrap: the whole filesystem read-only, writable only the worktree, the
  # output dir, the config dir and $TMPDIR; the network is shared. auto = bwrap on Linux when it exists and the parent is
  # not a Codex sandbox (nesting fails there; the parent's sandbox applies), and when it can actually start.
  bw=(bwrap --ro-bind / / --dev /dev --proc /proc --bind "$dir" "$dir" --bind "$out" "$out" --bind "$cfgdir" "$cfgdir"
    --bind "$tmproot" "$tmproot" --die-with-parent)
  confine=none
  case "$CONFINE" in
    bwrap) confine=bwrap ;;
    # required: bwrap, except inside a sandboxed Codex parent (nesting fails; the parent's sandbox applies there)
    required) if [ "$parent_sandboxed" = 1 ]; then
                echo "confine: inside a sandboxed Codex parent; its sandbox applies" >> "$out/transcript.log"
              else confine=bwrap; fi ;;
    auto) if [ "$(uname -s)" = Linux ] && command -v bwrap >/dev/null 2>&1 && [ "$parent_sandboxed" = 0 ]; then confine=bwrap; fi ;;
  esac
  if [ "$confine" = bwrap ]; then
    if ! command -v bwrap >/dev/null 2>&1; then
      echo "QWEN_CONFINE=$CONFINE but bwrap is not installed" >> "$out/transcript.log"; finish misconfigured 14
    fi
    if ! bwrap --ro-bind / / --dev /dev --proc /proc --die-with-parent true >/dev/null 2>&1; then
      if [ "$CONFINE" != auto ]; then echo "QWEN_CONFINE=$CONFINE but bwrap cannot start here" >> "$out/transcript.log"; finish misconfigured 14; fi
      echo "confine: bwrap cannot start here (user namespaces?); running unconfined" >> "$out/transcript.log"; confine=none
    fi
  fi
  if [ "$confine" = bwrap ]; then pi_args=("${bw[@]}" -- "$PI" "${pi_args[@]}"); else pi_args=("$PI" "${pi_args[@]}"); fi
  ${launch[@]+"${launch[@]}"} ${guard[@]+"${guard[@]}"} "${pi_args[@]}" < "$cfgdir/brief.md" > "$out/answer.txt" 2>> "$out/transcript.log" &
  pid=$!
fi

# 6. watch: progress = a file created or modified in the worktree (not .git, node_modules, target, dist, build, .venv,
#    __pycache__: build output must not mask a stall; nor our own output or config dirs), OR growth of Pi's session.
start=$SECONDS; last=$SECONDS
while kill -0 "$pid" 2>/dev/null; do
  sleep "$POLL" 9>&- & wait $!   # interruptible by the signal trap; the child must not keep the slot lock
  if [ -n "$(find "$dir" -mindepth 1 \( -name .git -o -name node_modules -o -name target -o -name dist -o -name build -o -name .venv -o -name __pycache__ -o -path "$out" -o -path "$cfgdir" \) -prune -o -type f -newer "$marker" -print -quit 2>/dev/null)" ] ||
     { [ "$HARNESS" = pi ] && [ -d "$out/session" ] && [ -n "$(find "$out/session" -type f -newer "$marker" -print -quit 2>/dev/null)" ]; }; then
    : > "$marker"; last=$SECONDS
  fi
  if [ $((SECONDS - start)) -ge "$TOTAL" ]; then kill_tree; wait "$pid" 2>/dev/null; finish deadline 12; fi
  if [ "$NOPROG" -gt 0 ] && [ $((SECONDS - last)) -ge "$NOPROG" ]; then kill_tree; wait "$pid" 2>/dev/null; finish no-progress 11; fi
done
wait "$pid"; rc=$?
[ "$rc" -eq 124 ] && finish deadline 12
[ "$rc" -eq 0 ] && finish ok 0
finish failed 13
