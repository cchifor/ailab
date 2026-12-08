#!/usr/bin/env bash
# Tests for the qwen-subagent helper, with a fake pi (no network, no key). Needs bash, jq, sed, find, node (for the fake HTTP server).
#   bash scripts/qwen-subagent/test-qwen-subagent.sh
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
T=$(mktemp -d "${TMPDIR:-/tmp}/qwen-test-XXXXXX"); trap 'rm -rf "$T"' EXIT
FAILS=0
ok() { echo "  ok: $1"; }
bad() { echo "  FAIL: $1"; FAILS=$((FAILS + 1)); }
SECRET="sk-test-SECRET-123"
printf '%s\n' "$SECRET" > "$T/key"
# A path as Pi is given it: cygpath -m under Git Bash/MSYS (C:/...), unchanged elsewhere.
native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }
mkdir -p "$T/wt"

# fake pi: keeps the config files and brief it was given, then behaves per FAKE_MODE
cat > "$T/fake-pi" <<'F'
#!/usr/bin/env bash
echo "args=$*" > "${FAKE_OUT:?}/seen-args"
ad=""; while [ $# -gt 0 ]; do [ "$1" = --agent-dir ] && { ad=$2; shift; }; shift; done
cp "$ad/models.json" "$FAKE_OUT/seen-models.json"; cp "$ad/settings.json" "$FAKE_OUT/seen-settings.json"
cat > "$FAKE_OUT/seen-brief"
case "$FAKE_MODE" in
  ok) echo done > "$PWD/result.txt" ;;
  hang) sleep 60 ;;
  work) for i in 1 2 3 4 5 6 7 8; do echo $i > "$PWD/f$i.txt"; sleep 1; done; sleep 60 ;;
  fail) exit 3 ;;
  child) sleep 300 & echo $! > "$FAKE_OUT/child.pid"; wait ;;
  logonly) for i in $(seq 1 60); do echo "thinking $i"; sleep 1; done ;;
esac
F
chmod +x "$T/fake-pi"

gone() { local p; p=$(cat "$1"); sleep 1; ! kill -0 "$p" 2>/dev/null; }  # pid file: the process no longer exists

run() { # <mode> [extra env as VAR=val ...]; sets RC, out dir $T/out-N
  local mode=$1; shift; N=$((${N:-0} + 1)); O="$T/out-$N"; mkdir -p "$O"
  env FAKE_MODE="$mode" FAKE_OUT="$O" PI_BIN="$T/fake-pi" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 "$@" \
    bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p "do it" -k "$T/key" -o "${OUTDIR:-$O}" >"$O/stdout" 2>&1
  RC=$?
}

# The key command Pi gets: !cat '<native path>', single quotes escaped POSIX-style ('\'').
keycmd() { local p; p=$(native "$1"); printf "!cat '%s'" "${p//\'/\'\\\'\'}"; }
# Run the rendered key command the way Pi does (a shell) and compare its output with the key, without printing either.
keycmd_reads_key() { local c; c=$(jq -r .providers.router.apiKey "$1") && [ "$(sh -c "${c#!}" 2>/dev/null)" = "$SECRET" ]; }

echo "template"
sed "s|__ROUTER_KEY_CMD__|x|" "$HERE/pi-models.json.template" | jq -e '.providers.router.api == "openai-completions" and .providers.router.compat.maxTokensField == "max_tokens" and (.providers.router.models[0] | .id == "qwen3.8-27b" and .maxTokens == 49152 and .contextWindow == 262144)' >/dev/null && ok "valid JSON with the limits" || bad "template JSON"
grep -q '"apiKey": "__ROUTER_KEY_CMD__"' "$HERE/pi-models.json.template" && ok "key is a command placeholder" || bad "placeholder"
jq -e '.compaction.enabled and .compaction.modelOverrides["router/qwen3.8-27b"].reserveTokens == 77824' "$HERE/pi-settings.json" >/dev/null && ok "settings: compaction reserve 77824" || bad "settings"

echo "ok run"
run ok
[ "$RC" = 0 ] && grep -q 'outcome=ok' "$T/out-$N/outcome.txt" && ok "exit 0, outcome ok" || bad "ok run rc=$RC"
EXPECT=$(keycmd "$T/key") jq -e '.providers.router.apiKey == env.EXPECT' "$T/out-$N/seen-models.json" >/dev/null && ok "models.json reads the key from its file" || bad "rendered apiKey"
keycmd_reads_key "$T/out-$N/seen-models.json" && ok "the key command yields the key" || bad "key command"
cmp -s "$HERE/pi-settings.json" "$T/out-$N/seen-settings.json" && ok "settings.json passed as is" || bad "settings copy"
! grep -rq "$SECRET" "$T/out-$N" && ok "key not in outputs or config" || bad "key leaked"
grep -q -- '-p --offline --no-approve --no-extensions --no-skills --no-prompt-templates --no-mcp --agent-dir ' "$T/out-$N/seen-args" && grep -q -- '--provider router --model qwen3.8-27b$' "$T/out-$N/seen-args" && ok "hermetic print mode, router model" || bad "args: $(cat "$T/out-$N/seen-args")"
[ "$(cat "$T/out-$N/seen-brief")" = "do it" ] && ok "brief on stdin" || bad "brief"
run ok QWEN_OUTPUT_TOKEN_MAX=40000
jq -e '.providers.router.models[0].maxTokens == 40000' "$T/out-$N/seen-models.json" >/dev/null && ok "QWEN_OUTPUT_TOKEN_MAX sets maxTokens" || bad "output cap override"
jq -e '.compaction.modelOverrides["router/qwen3.8-27b"].reserveTokens == 69632' "$T/out-$N/seen-settings.json" >/dev/null && ok "the compaction reserve follows the cap (40000 -> 69632)" || bad "reserve for cap 40000"
run ok QWEN_OUTPUT_TOKEN_MAX=4k9
[ "$RC" = 2 ] && [ ! -e "$T/out-$N/seen-args" ] && ok "a non-numeric cap is a usage error, pi not started" || bad "bad cap rc=$RC"

echo "key command self-check"
mkdir -p "$T/fakesh"; printf '#!/bin/bash
echo not-the-key
' > "$T/fakesh/sh"; chmod +x "$T/fakesh/sh"
run ok PATH="$T/fakesh:$PATH"
[ "$RC" = 14 ] && grep -q 'outcome=misconfigured' "$T/out-$N/outcome.txt" && [ ! -e "$T/out-$N/seen-args" ] && grep -q 'key command check failed' "$T/out-$N/transcript.log" && ! grep -rq "$SECRET" "$T/out-$N"   && ok "a key command that does not yield the key: exit 14, pi not started, key not logged" || bad "self-check rc=$RC"

echo "failed run"
run fail
[ "$RC" = 13 ] && ok "exit 13" || bad "fail rc=$RC"

echo "no-progress deadline"
run hang QWEN_NOPROGRESS_S=3 QWEN_TOTAL_DEADLINE_S=50
[ "$RC" = 11 ] && grep -q 'outcome=no-progress' "$T/out-$N/outcome.txt" && ok "killed with no-progress" || bad "no-progress rc=$RC"

echo "total deadline (progress keeps resetting no-progress)"
run work QWEN_NOPROGRESS_S=30 QWEN_TOTAL_DEADLINE_S=4
[ "$RC" = 12 ] && ok "killed at the total deadline" || bad "deadline rc=$RC"

echo "relative -k and -o, run from outside the worktree"
mkdir -p "$T/cwd"; O="$T/out-rel"; mkdir -p "$O"
( cd "$T/cwd" && cp ../key ./rkey && env FAKE_MODE=ok FAKE_OUT="$O" PI_BIN="$T/fake-pi" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 \
    bash "$HERE/run-qwen-agent.sh" -C ../wt -p x -k rkey -o relout >/dev/null 2>&1 )
RC=$?
if [ "$RC" = 0 ] && [ -f "$T/cwd/relout/outcome.txt" ] && EXPECT=$(keycmd "$T/cwd/rkey") jq -e '.providers.router.apiKey == env.EXPECT' "$O/seen-models.json" >/dev/null
then ok "output dir and key path resolved against the caller's cwd"; else bad "relative paths rc=$RC"; fi

echo "log output alone is not progress (-o inside the worktree)"
OUTDIR="$T/wt/logs" run logonly QWEN_NOPROGRESS_S=4 QWEN_TOTAL_DEADLINE_S=50
[ "$RC" = 11 ] && ok "transcript writes do not count as progress" || bad "logonly rc=$RC"
unset OUTDIR

echo "process tree is killed"
run child QWEN_NOPROGRESS_S=3 QWEN_TOTAL_DEADLINE_S=50
if [ "$RC" = 11 ] && gone "$T/out-$N/child.pid"; then ok "child gone after the no-progress deadline"; else bad "child alive after deadline (rc=$RC)"; fi
run child QWEN_NOPROGRESS_S=50 QWEN_TOTAL_DEADLINE_S=3
if [ "$RC" = 12 ] && gone "$T/out-$N/child.pid"; then ok "child gone after the total deadline"; else bad "child alive after total deadline (rc=$RC)"; fi
N=$((N + 1)); O="$T/out-$N"; mkdir -p "$O"
env FAKE_MODE=child FAKE_OUT="$O" PI_BIN="$T/fake-pi" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 QWEN_NOPROGRESS_S=50 \
  bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$T/key" -o "$O/o" >/dev/null 2>&1 &
W=$!
for _ in $(seq 1 20); do [ -s "$O/child.pid" ] && break; sleep 0.5; done
kill -TERM "$W"; wait "$W" 2>/dev/null; RC=$?
if [ "$RC" = 130 ] && gone "$O/child.pid"; then ok "SIGTERM to the wrapper: exit 130, child gone"; else bad "SIGTERM rc=$RC"; fi

sigtest() { # <signal> <expected exit>: send it to a running wrapper; its agent child must be gone
  N=$((N + 1)); O="$T/out-$N"; mkdir -p "$O"
  env FAKE_MODE=child FAKE_OUT="$O" PI_BIN="$T/fake-pi" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 QWEN_NOPROGRESS_S=50 \
    bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$T/key" -o "$O/o" >/dev/null 2>&1 &
  W=$!
  for _ in $(seq 1 20); do [ -s "$O/child.pid" ] && break; sleep 0.5; done
  kill -"$1" "$W"; wait "$W" 2>/dev/null; RC=$?
  if [ "$RC" = "$2" ] && gone "$O/child.pid"; then ok "SIG$1 to the wrapper: exit $2, child gone"; else bad "SIG$1 rc=$RC"; fi
}
sigtest HUP 130
# (no QUIT test: bash starts background jobs with SIGQUIT ignored, so a backgrounded wrapper never sees it)

echo "SIGKILL of the wrapper: the timeout backstop still ends the agent at the total deadline"
if command -v timeout >/dev/null 2>&1; then
  N=$((N + 1)); O="$T/out-$N"; mkdir -p "$O"
  env FAKE_MODE=child FAKE_OUT="$O" PI_BIN="$T/fake-pi" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 QWEN_NOPROGRESS_S=50 QWEN_TOTAL_DEADLINE_S=3 \
    bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$T/key" -o "$O/o" >/dev/null 2>&1 &
  W=$!
  for _ in $(seq 1 20); do [ -s "$O/child.pid" ] && break; sleep 0.5; done
  kill -KILL "$W"; wait "$W" 2>/dev/null
  CP=$(cat "$O/child.pid"); sleep 1
  kill -0 "$CP" 2>/dev/null && alive_at_1s=1 || alive_at_1s=0
  sleep 10
  if [ "$alive_at_1s" = 1 ] && ! kill -0 "$CP" 2>/dev/null; then ok "agent child outlived the wrapper, then ended by the deadline"; else bad "backstop (alive_at_1s=$alive_at_1s)"; fi
else echo "  skip: no timeout command"; fi

echo "key path with special characters"
for name in 'we&ird | dir' 'q"uote\back' "it's" 'dollar $HOME x'; do
  KD="$T/$name"
  # Git Bash/MSYS stores | " \ in names as private-use characters that native Windows programs cannot open, so such
  # a key path cannot work on Windows: nothing to test there.
  if command -v cygpath >/dev/null 2>&1 && case "$name" in *[\|\"\\]*) true ;; *) false ;; esac; then
    echo "  skip: '$name' cannot be a native Windows path"; continue
  fi
  if ! mkdir -p "$KD" 2>/dev/null || ! cp "$T/key" "$KD/key" 2>/dev/null; then echo "  skip: this filesystem cannot hold '$name'"; continue; fi
  N=$((N + 1)); O="$T/out-$N"; mkdir -p "$O"
  env FAKE_MODE=ok FAKE_OUT="$O" PI_BIN="$T/fake-pi" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 \
    bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$KD/key" -o "$O/o" >/dev/null 2>&1; RC=$?
  # jq takes the expected string from the environment: no quoting layer in the test itself
  if [ "$RC" = 0 ] && EXPECT=$(keycmd "$(cd "$KD" && pwd)/key") jq -e '.providers.router.apiKey == env.EXPECT' "$O/seen-models.json" >/dev/null && keycmd_reads_key "$O/seen-models.json"
  then ok "key command intact and readable for '$name'"; else bad "key command for '$name' (rc=$RC)"; fi
done

echo "probe (fake HTTP server; it records only whether Authorization was sent)"
cat > "$T/srv.js" <<'JS'
const http = require('http'), fs = require('fs');
const [mode, portFile, authFile] = process.argv.slice(2);
const s = http.createServer((req, res) => {
  fs.writeFileSync(authFile, req.headers.authorization ? 'present' : 'absent');
  req.resume();
  const send = (c, b) => { res.writeHead(c, { 'Content-Type': 'application/json' }); res.end(b); };
  if (mode === '503') send(503, '{"error":"down"}');
  else if (mode === '429') send(429, '{"error":"busy"}');
  else if (mode === 'cap') send(200, '{"error":{"code":"CAPACITY_UNAVAILABLE"}}');
  else if (mode === '401') send(401, '{"error":"bad key"}');
  else send(200, '{"choices":[]}');
});
s.listen(0, '127.0.0.1', () => fs.writeFileSync(portFile, String(s.address().port)));
JS
probe() { # <server mode> <expected exit> <expected outcome>
  local pf="$T/port-$1" af="$T/auth-$1" po="$T/pout-$1" sp; rm -f "$pf" "$af"; mkdir -p "$po"
  ( cd "$T" && exec node srv.js "$1" "port-$1" "auth-$1" ) & sp=$!
  for _ in $(seq 1 40); do [ -s "$pf" ] && break; sleep 0.25; done
  env FAKE_MODE=ok FAKE_OUT="$po" PI_BIN="$T/fake-pi" QWEN_ROUTER_URL="http://127.0.0.1:$(cat "$pf")/v1" \
    QWEN_POLL_S=1 bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$T/key" -o "$po" >/dev/null 2>&1
  RC=$?; kill "$sp" 2>/dev/null
  if [ "$RC" = "$2" ] && grep -q "outcome=$3" "$po/outcome.txt" && [ "$(cat "$af")" = present ] && ! grep -rq "$SECRET" "$po"
  then ok "$1 -> $3 ($2), Authorization sent, key not logged"; else bad "probe $1: rc=$RC want $2/$3"; fi
}
probe 503 10 unavailable
probe 429 10 unavailable
probe cap 10 unavailable
probe 401 14 misconfigured
if grep -q 'bad key' "$T/pout-401/transcript.log"; then ok "401 body is in transcript.log"; else bad "401 body missing"; fi
probe 200 0 ok
mkdir -p "$T/out-u"
env PI_BIN="$T/fake-pi" QWEN_ROUTER_URL=http://127.0.0.1:9/v1 bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$T/key" -o "$T/out-u" >/dev/null 2>&1
RC=$?
if [ "$RC" = 10 ] && grep -q 'outcome=unavailable' "$T/out-u/outcome.txt"; then ok "connection error -> unavailable (10)"; else bad "connection error rc=$RC"; fi

echo "installer"
bash "$HERE/install.sh" --dest "$T/inst" >/dev/null && bash "$HERE/install.sh" --dest "$T/inst" | grep -c unchanged | grep -q 4 && ok "idempotent" || bad "installer"

[ "$FAILS" = 0 ] && echo "ALL PASSED" || { echo "$FAILS FAILED"; exit 1; }
