#!/usr/bin/env bash
# run-qwen-agent.sh: run one opencode agent on the router's qwen3.8-27b, with deadlines.
#
#   run-qwen-agent.sh -C <worktree> -p "<brief>" | -f <brief-file>  [-k <router-key-file>] [-o <outdir>]
#
# Steps: probe the router (1 token) -> render the opencode config from the template -> run `opencode run`
# in <worktree> -> watch it: kill it at the total deadline or when no file in <worktree> changed for the
# no-progress deadline. Writes <outdir>/transcript.log and <outdir>/outcome.txt, prints the outcome line.
#
# Exit codes: 0 ok | 10 unavailable (use Haiku) | 11 no-progress | 12 deadline | 13 opencode failed | 2 usage.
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
dir=$(cd "$dir" && pwd)
[ -n "$out" ] || out=$(mktemp -d "${TMPDIR:-/tmp}/qwen-subagent-XXXXXX")
mkdir -p "$out" || exit 2
cfgdir=$(mktemp -d "${TMPDIR:-/tmp}/qwen-cfg-XXXXXX") || exit 2
chmod 700 "$cfgdir"
pid=""
cleanup() { rm -rf "$cfgdir"; }
trap cleanup EXIT

finish() { # <outcome> <exit code>
  echo "outcome=$1 exit=$2 model=$MODEL worktree=$dir transcript=$out/transcript.log" | tee "$out/outcome.txt"
  exit "$2"
}

# 1. availability probe: one token. 503/429/CAPACITY_UNAVAILABLE, a connection error or a timeout -> unavailable.
if [ "${QWEN_SKIP_PROBE:-0}" != 1 ]; then
  printf 'Authorization: Bearer %s\n' "$(tr -d '\r\n' < "$key")" > "$cfgdir/hdr"   # a header file keeps it off argv
  code=$(curl -sS -m 30 -o "$cfgdir/probe.json" -w '%{http_code}' -H "@$cfgdir/hdr" -H 'Content-Type: application/json' \
    -d "{\"model\":\"$MODEL\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"ping\"}]}" \
    "$URL/chat/completions" 2>>"$out/transcript.log") || code=000
  if [ "$code" != 200 ] || grep -q CAPACITY_UNAVAILABLE "$cfgdir/probe.json" 2>/dev/null; then
    echo "probe: HTTP $code, not using Qwen" >> "$out/transcript.log"
    finish unavailable 10
  fi
  rm -f "$cfgdir/hdr" "$cfgdir/probe.json"
fi

# 2. config from the template; only the key file's PATH goes in (sed-escaped).
esc=$(printf '%s' "$key" | sed 's/[\\&|]/\\&/g')
sed "s|__ROUTER_KEY_FILE__|$esc|" "$TEMPLATE" > "$cfgdir/opencode.json" || exit 2

# 3. run opencode (stdin closed: it must not wait for input).
marker="$cfgdir/marker"; : > "$marker"
export OPENCODE_CONFIG="$cfgdir/opencode.json"
export OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX="${QWEN_OUTPUT_TOKEN_MAX:-49152}"
cd "$dir" || exit 2
if command -v setsid >/dev/null 2>&1; then
  setsid "$OPENCODE" run --model "router/$MODEL" "$brief" < /dev/null > "$out/transcript.log" 2>&1 &
else
  "$OPENCODE" run --model "router/$MODEL" "$brief" < /dev/null > "$out/transcript.log" 2>&1 &
fi
pid=$!

kill_tree() {
  kill -TERM -- "-$pid" 2>/dev/null   # own process group (setsid)
  kill -TERM "$pid" 2>/dev/null
  if [ -r "/proc/$pid/winpid" ]; then taskkill //F //T //PID "$(cat "/proc/$pid/winpid")" >/dev/null 2>&1; fi
  sleep 1; kill -KILL -- "-$pid" 2>/dev/null; kill -KILL "$pid" 2>/dev/null
}

# 4. watch: any file (outside .git, node_modules) created or modified since the last change counts as progress.
start=$SECONDS; last=$SECONDS
while kill -0 "$pid" 2>/dev/null; do
  sleep "$POLL"
  if [ -n "$(find "$dir" \( -name .git -o -name node_modules \) -prune -o -type f -newer "$marker" -print -quit 2>/dev/null)" ]; then
    : > "$marker"; last=$SECONDS
  fi
  if [ $((SECONDS - start)) -ge "$TOTAL" ]; then kill_tree; wait "$pid" 2>/dev/null; finish deadline 12; fi
  if [ $((SECONDS - last)) -ge "$NOPROG" ]; then kill_tree; wait "$pid" 2>/dev/null; finish no-progress 11; fi
done
wait "$pid"; rc=$?
[ "$rc" -eq 0 ] && finish ok 0
finish failed 13
