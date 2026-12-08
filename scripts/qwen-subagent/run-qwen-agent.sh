#!/usr/bin/env bash
# run-qwen-agent.sh: run one Pi coding agent on the router's qwen3.8-27b, with deadlines.
#
#   run-qwen-agent.sh -C <worktree> -p "<brief>" | -f <brief-file>  [-k <router-key-file>] [-o <outdir>]
#
# Steps: probe the router (1 token) -> render Pi's models.json from the template, next to pi-settings.json, in a
# private agent dir -> run `pi -p` in <worktree> with the brief on stdin -> watch it: kill it at the total deadline or
# when no file in <worktree> changed for the no-progress deadline. Writes <outdir>/transcript.log and
# <outdir>/outcome.txt (Pi's session goes to <outdir>/session), prints the outcome line.
#
# Exit codes: 0 ok | 10 unavailable (use Haiku) | 11 no-progress | 12 deadline | 13 pi failed (an error, or the final
#   answer stopped at the output limit) | 14 misconfigured (probe got 400/401/403/404...: fix the key or setup, it is not
#   a capacity problem) | 130 interrupted | 2 usage.
# The key is never printed or copied: models.json holds only a command that reads the key FILE (`!cat '<path>'`).
# Env: QWEN_ROUTER_KEY_FILE, QWEN_TOTAL_DEADLINE_S (2700), QWEN_NOPROGRESS_S (900), QWEN_POLL_S (10),
#      QWEN_ROUTER_URL, QWEN_MODEL, QWEN_OUTPUT_TOKEN_MAX (49152), QWEN_SKIP_PROBE=1, PI_BIN (pi).
# Pi: @earendil-works/pi-coding-agent 1.8.0, pinned. NOT the deprecated @mariozechner package: it caps output at 32000.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
TEMPLATE="${QWEN_TEMPLATE:-$HERE/pi-models.json.template}"
SETTINGS="${QWEN_SETTINGS:-$HERE/pi-settings.json}"
URL="${QWEN_ROUTER_URL:-https://router.chifor.me/v1}"
MODEL="${QWEN_MODEL:-qwen3.8-27b}"
TOTAL="${QWEN_TOTAL_DEADLINE_S:-2700}"
NOPROG="${QWEN_NOPROGRESS_S:-900}"
POLL="${QWEN_POLL_S:-10}"
PI="${PI_BIN:-pi}"
key="${QWEN_ROUTER_KEY_FILE:-}"; dir=""; brief=""; out=""

usage() { echo 'usage: run-qwen-agent.sh -C <worktree> (-p "<brief>" | -f <file>) [-k <key-file>] [-o <outdir>]' >&2; exit 2; }
while getopts "C:p:f:k:o:" o; do
  case "$o" in
    C) dir=$OPTARG ;; p) brief=$OPTARG ;; f) brief=$(cat "$OPTARG") || exit 2 ;;
    k) key=$OPTARG ;; o) out=$OPTARG ;; *) usage ;;
  esac
done
[ -d "$dir" ] && [ -n "$brief" ] && [ -f "$key" ] || usage
# Absolute paths now, before any cd: the key and the output dir may be given relative to the caller.
dir=$(cd "$dir" && pwd)
key="$(cd "$(dirname "$key")" && pwd)/$(basename "$key")"
# Paths handed to Pi (node.exe on Windows). Under Git Bash/MSYS `pwd` gives /c/Users/... and mktemp /tmp/...; Pi
# converts /c/... in its file tools but not /tmp/..., and Git Bash converts argv only when MSYS_NO_PATHCONV is unset.
# So give Pi the C:/Users/... form explicitly. Bash itself keeps using the POSIX paths.
native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s\n' "$1"; fi; }
[ -n "$out" ] || out=$(mktemp -d "${TMPDIR:-/tmp}/qwen-subagent-XXXXXX")
mkdir -p "$out" || exit 2
out=$(cd "$out" && pwd)
cfgdir=$(mktemp -d "${TMPDIR:-/tmp}/qwen-cfg-XXXXXX") || exit 2
chmod 700 "$cfgdir"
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
cleanup() { rm -rf "$cfgdir"; }
on_signal() { [ -n "$pid" ] && kill_tree; echo "outcome=interrupted exit=130" > "$out/outcome.txt"; exit 130; }
trap cleanup EXIT
trap on_signal INT TERM HUP QUIT   # HUP: a backgrounded wrapper usually dies of it when its session goes

finish() { # <outcome> <exit code>
  echo "outcome=$1 exit=$2 model=$MODEL worktree=$dir transcript=$out/transcript.log" | tee "$out/outcome.txt"
  exit "$2"
}

# 1. availability probe: one token. 5xx, 429, CAPACITY_UNAVAILABLE, a connection error or a timeout -> unavailable.
#    Any other non-200 (400/401/403/404...) -> misconfigured: the setup is wrong, not the capacity.
if [ "${QWEN_SKIP_PROBE:-0}" != 1 ]; then
  printf 'Authorization: Bearer %s\n' "$(tr -d '\r\n' < "$key")" > "$cfgdir/hdr"   # a header file keeps it off argv
  code=$(curl -sS -m 30 -o "$cfgdir/probe.json" -w '%{http_code}' -H "@$cfgdir/hdr" -H 'Content-Type: application/json' \
    -d "{\"model\":\"$MODEL\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"ping\"}]}" \
    "$URL/chat/completions" 2>>"$out/transcript.log") || code=000
  {
    echo "probe: HTTP $code"
    head -c 2000 "$cfgdir/probe.json" 2>/dev/null; echo   # the response body; the key and headers are never logged
  } >> "$out/transcript.log"
  if [ "$code" = 000 ] || [ "$code" = 429 ] || [ "${code#5}" != "$code" ] || grep -q CAPACITY_UNAVAILABLE "$cfgdir/probe.json" 2>/dev/null; then
    finish unavailable 10
  fi
  [ "$code" = 200 ] || finish misconfigured 14
  rm -f "$cfgdir/hdr" "$cfgdir/probe.json"
fi

# 2. Pi's agent dir = $cfgdir: models.json from the template, settings.json as is. Only the key file's PATH goes in,
#    inside the command `!cat '<path>'` that Pi runs to get the key (Git Bash on Windows, /bin/sh elsewhere; its
#    output is the key, never logged). POSIX single-quote escaping, then JSON escaping, both with subst below: not
#    ${var//pat/repl}, whose quoting rules differ between bash 3.2, 5.1 and 5.2, and not sed/awk, where & and \ are special.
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
nkey=$(native "$key")
kcs="!cat '$(subst "$nkey" "$sq" "$sq$bs$sq$sq")'"   # the shell command, before JSON escaping
# Self-check: the command must print exactly the key. Neither value is printed. A mismatch, or a key file the shell
# cannot read, is a setup problem: exit 14.
if [ "$(sh -c "${kcs#!}" 2>/dev/null)" != "$(cat "$key")" ]; then
  echo "key command check failed: the rendered command does not read the key file (path: $nkey)" >> "$out/transcript.log"
  finish misconfigured 14
fi
kc=$(subst "$kcs" "$bs" "$bs$bs"); kc=$(subst "$kc" "$dq" "$bs$dq")
tpl=$(cat "$TEMPLATE") || exit 2
tpl="${tpl%%__ROUTER_KEY_CMD__*}$kc${tpl#*__ROUTER_KEY_CMD__}"
settings=$(cat "$SETTINGS") || exit 2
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

# 3. run Pi in print mode, hermetic: no network but the router (--offline), and no user or project extensions,
#    skills, prompt templates, MCP or project-local settings. The repo's AGENTS.md/CLAUDE.md still load, as context.
#    Its own process group where setsid exists.
marker="$cfgdir/marker"; : > "$marker"
cd "$dir" || exit 2
# Backstop that outlives this script (SIGKILL): coreutils timeout ends the agent at the total deadline + 5 s
# (the watcher below normally fires first). Without timeout (stock macOS) only the watcher enforces it.
guard=(); command -v timeout >/dev/null 2>&1 && guard=(timeout -k 60 "$((TOTAL + 5))")
launch=(); command -v setsid >/dev/null 2>&1 && launch=(setsid)
${launch[@]+"${launch[@]}"} ${guard[@]+"${guard[@]}"} "$PI" -p --offline --no-approve \
  --no-extensions --no-skills --no-prompt-templates --no-mcp \
  --agent-dir "$(native "$cfgdir")" --session-dir "$(native "$out/session")" \
  --provider router --model "$MODEL" < "$cfgdir/brief.md" >> "$out/transcript.log" 2>&1 &   # >>: keep the probe lines above
pid=$!

# 4. watch: a file created or modified in the worktree (not .git, node_modules, our own output or config dirs) is progress.
start=$SECONDS; last=$SECONDS
while kill -0 "$pid" 2>/dev/null; do
  sleep "$POLL" & wait $!   # interruptible by the signal trap
  if [ -n "$(find "$dir" \( -name .git -o -name node_modules -o -path "$out" -o -path "$cfgdir" \) -prune -o -type f -newer "$marker" -print -quit 2>/dev/null)" ]; then
    : > "$marker"; last=$SECONDS
  fi
  if [ $((SECONDS - start)) -ge "$TOTAL" ]; then kill_tree; wait "$pid" 2>/dev/null; finish deadline 12; fi
  if [ $((SECONDS - last)) -ge "$NOPROG" ]; then kill_tree; wait "$pid" 2>/dev/null; finish no-progress 11; fi
done
wait "$pid"; rc=$?
[ "$rc" -eq 124 ] && finish deadline 12
[ "$rc" -eq 0 ] && finish ok 0
finish failed 13
