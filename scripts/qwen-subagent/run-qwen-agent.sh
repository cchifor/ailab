#!/usr/bin/env bash
# run-qwen-agent.sh: run one opencode agent on the router's qwen3.8-27b, with deadlines.
#
#   run-qwen-agent.sh -C <worktree> -p "<brief>" | -f <brief-file>  [-k <router-key-file>] [-o <outdir>]
#
# Steps: probe the router (1 token) -> render the opencode config from the template -> run `opencode run`
# in <worktree> -> watch it: kill it at the total deadline or when no file in <worktree> changed for the
# no-progress deadline. Writes <outdir>/transcript.log and <outdir>/outcome.txt, prints the outcome line.
#
# Exit codes: 0 ok | 10 unavailable (use Haiku) | 11 no-progress | 12 deadline | 13 opencode failed
#   | 14 misconfigured (probe got 400/401/403/404...: fix the key or setup, it is not a capacity problem) | 130 interrupted | 2 usage.
# The key is never printed or copied: the config holds only the key FILE's path ({file:...}).
# Env: QWEN_ROUTER_KEY_FILE, QWEN_TOTAL_DEADLINE_S (2700), QWEN_NOPROGRESS_S (900), QWEN_POLL_S (10),
#      QWEN_ROUTER_URL, QWEN_MODEL, QWEN_OUTPUT_TOKEN_MAX (49152), QWEN_SKIP_PROBE=1, OPENCODE_BIN (opencode).
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
TEMPLATE="${QWEN_TEMPLATE:-$HERE/opencode.json.template}"
URL="${QWEN_ROUTER_URL:-https://router.chifor.me/v1}"
MODEL="${QWEN_MODEL:-qwen3.8-27b}"
TOTAL="${QWEN_TOTAL_DEADLINE_S:-2700}"
NOPROG="${QWEN_NOPROGRESS_S:-900}"
POLL="${QWEN_POLL_S:-10}"
OPENCODE="${OPENCODE_BIN:-opencode}"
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
# The path opencode reads. Under Git Bash/MSYS `pwd` gives /c/Users/..., which a native Windows opencode.exe cannot
# open ("bad file reference"): give it the C:/Users/... form. Bash itself keeps using $key.
okey=$key; command -v cygpath >/dev/null 2>&1 && okey=$(cygpath -m "$key")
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

# 2. config from the template; only the key file's PATH goes in, as a JSON-escaped string. Plain bash string
#    surgery (no sed/awk replacement syntax, where & and backslash are special).
tpl=$(cat "$TEMPLATE") || exit 2
esc=${okey//\\/\\\\}; esc=${esc//\"/\\\"}
printf '%s\n' "${tpl%%__ROUTER_KEY_FILE__*}$esc${tpl#*__ROUTER_KEY_FILE__}" > "$cfgdir/opencode.json" || exit 2

# 3. run opencode (stdin closed: it must not wait for input), in its own process group where setsid exists.
marker="$cfgdir/marker"; : > "$marker"
export OPENCODE_CONFIG="$cfgdir/opencode.json"
export OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX="${QWEN_OUTPUT_TOKEN_MAX:-49152}"
cd "$dir" || exit 2
# Backstop that outlives this script (SIGKILL): coreutils timeout ends the agent at the total deadline + 5 s
# (the watcher below normally fires first). Without timeout (stock macOS) only the watcher enforces it.
guard=(); command -v timeout >/dev/null 2>&1 && guard=(timeout -k 60 "$((TOTAL + 5))")
launch=(); command -v setsid >/dev/null 2>&1 && launch=(setsid)
${launch[@]+"${launch[@]}"} ${guard[@]+"${guard[@]}"} "$OPENCODE" run --model "router/$MODEL" "$brief" < /dev/null >> "$out/transcript.log" 2>&1 &   # >>: keep the probe lines above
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
