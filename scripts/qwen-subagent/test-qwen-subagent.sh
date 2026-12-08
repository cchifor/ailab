#!/usr/bin/env bash
# Tests for the qwen-subagent helper, with a fake pi and a fake codex (no network, no key). Needs bash, jq, sed, find, node
# (for the fake HTTP server); flock (util-linux) and bwrap are optional: their tests are skipped without them.
#   bash scripts/qwen-subagent/test-qwen-subagent.sh
set -uo pipefail
# A run inside a qwen agent, or a shell with QWEN_* set, must not change what is tested.
unset CODEX_TOOL_CALL_ID
for v in $(compgen -e | grep '^QWEN_'); do unset "$v"; done
export QWEN_CONFINE=none   # tests opt in to bwrap where they test it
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
echo "${QWEN_AGENT_DEPTH-unset}" > "$FAKE_OUT/seen-depth"
ad=""; sd=""; model=""
while [ $# -gt 0 ]; do
  case "$1" in --agent-dir) ad=$2; shift ;; --session-dir) sd=$2; shift ;; --model) model=$2; shift ;; esac
  shift
done
# the first session event goes in before the (slow on Windows) checks below, so the no-progress clock starts fed
[ "$FAKE_MODE" = session ] && { mkdir -p "$sd"; echo "event 0" >> "$sd/s.jsonl"; }
cp "$ad/models.json" "$FAKE_OUT/seen-models.json"; cp "$ad/settings.json" "$FAKE_OUT/seen-settings.json"
cat > "$FAKE_OUT/seen-brief"
# Like the real Pi: --model must be a model id of models.json, and the compaction override must be keyed router/<model>
# (else Pi silently uses its default reserve).
jq -e --arg m "$model" '.providers.router.models | map(.id) | index($m) != null' "$ad/models.json" >/dev/null || { echo "model '$model' is not in models.json" >&2; exit 7; }
jq -e --arg k "router/$model" '.compaction.modelOverrides | has($k)' "$ad/settings.json" >/dev/null || { echo "no modelOverrides key router/$model" >&2; exit 8; }
case "$FAKE_MODE" in
  ok) echo done > "$PWD/result.txt"; echo "ANSWER from pi" ;;
  session) for i in 1 2 3 4 5 6 7 8 9; do echo "event $i" >> "$sd/s.jsonl"; sleep 1; done; echo "ANSWER from pi" ;;
  commit) echo c > "$PWD/f.txt"; git add f.txt && git -c user.name=t -c user.email=t@t commit -qm viabwrap > "$FAKE_OUT/commit-out" 2>&1 ;;
  leak) sleep 30 & echo $! > "$FAKE_OUT/child.pid"; echo "ANSWER from pi" ;;   # a stray background process, then a normal exit
  sessloop) mkdir -p "$sd"; for i in $(seq 1 60); do echo "event $i" >> "$sd/s.jsonl"; sleep 1; done ;;   # a session that never stops growing, no file touched
  gitprobe)
    { echo x > "$FAKE_GD/hooks/pre-commit" 2>/dev/null && echo hooks=written || echo hooks=blocked
      echo "[core]" >> "$FAKE_GD/config" 2>/dev/null && echo config=written || echo config=blocked
      echo x > "$FAKE_GD/info/attributes" 2>/dev/null && echo info=written || echo info=blocked; } > "$FAKE_OUT/gitprobe"
    echo c2 > "$PWD/g.txt"; git add g.txt && git -c user.name=t -c user.email=t@t commit -qm viabwrap > "$FAKE_OUT/commit-out" 2>&1 ;;
  confine)
    if echo x > "$FAKE_OUTSIDE/f" 2>/dev/null; then echo written > "$FAKE_OUT/outside-result"; else echo blocked > "$FAKE_OUT/outside-result"; fi
    echo y > "$PWD/inside.txt" ;;
  hang) sleep 60 ;;
  work) for i in 1 2 3 4 5 6 7 8; do echo $i > "$PWD/f$i.txt"; sleep 1; done; sleep 60 ;;
  fail) exit 3 ;;
  child) sleep 300 & echo $! > "$FAKE_OUT/child.pid"; wait ;;
  logonly) for i in $(seq 1 60); do echo "thinking $i"; sleep 1; done ;;
esac
F
chmod +x "$T/fake-pi"

# fake codex: keeps its argv, brief and private CODEX_HOME contents; behaves per FAKE_MODE; writes its last message to
# the --output-last-message file
cat > "$T/fake-codex" <<'F'
#!/usr/bin/env bash
echo "args=$*" > "${FAKE_OUT:?}/seen-args"
echo "$CODEX_HOME" > "$FAKE_OUT/seen-home"
ls "$CODEX_HOME" > "$FAKE_OUT/seen-home-files" 2>&1
msg=""; while [ $# -gt 0 ]; do [ "$1" = --output-last-message ] && { msg=$2; shift; }; shift; done
cat > "$FAKE_OUT/seen-brief"
case "$FAKE_MODE" in
  ok) echo done > "$PWD/result.txt"; echo "ANSWER from codex" > "$msg" ;;
  hang) sleep 60 ;;
  fail) exit 3 ;;
  leak) sleep 30 & echo $! > "$FAKE_OUT/child.pid"; echo "ANSWER from codex" > "$msg" ;;
esac
F
chmod +x "$T/fake-codex"

gone() { local p; p=$(cat "$1"); sleep 1; ! kill -0 "$p" 2>/dev/null; }  # pid file: the process no longer exists

run() { # <mode> [extra env as VAR=val ...]; sets RC, out dir $T/out-N
  local mode=$1; shift; N=$((${N:-0} + 1)); O="$T/out-$N"; mkdir -p "$O"
  env FAKE_MODE="$mode" FAKE_OUT="$O" PI_BIN="$T/fake-pi" CODEX_BIN="$T/fake-codex" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 "$@" \
    ${RUNPFX[@]+"${RUNPFX[@]}"} bash "$HERE/run-qwen-agent.sh" -C "${WT:-$T/wt}" -p "do it" ${keyargs[@]+"${keyargs[@]}"} ${xargs_[@]+"${xargs_[@]}"} -o "${OUTDIR:-$O}" >"$O/so" 2>"$O/se"
  RC=$?
  cat "$O/so" "$O/se" > "$O/stdout"
}
keyargs=(-k "$T/key"); xargs_=(); RUNPFX=()   # the key arguments, and extra recipe flags (-r), of run()
started() { [ -e "$T/out-$N/seen-args" ]; }   # the agent was started in the last run()

# The key command Pi gets: !cat '<native path>', single quotes escaped POSIX-style ('\'').
keycmd() { local p; p=$(native "$1"); printf "!cat '%s'" "${p//\'/\'\\\'\'}"; }
# Run the rendered key command the way Pi does (a shell) and compare its output with the key, without printing either.
keycmd_reads_key() { local c; c=$(jq -r .providers.router.apiKey "$1") && [ "$(sh -c "${c#!}" 2>/dev/null)" = "$SECRET" ]; }

echo "template"
sed "s|__ROUTER_KEY_CMD__|x|;s|__MODEL_ID__|qwen3.8-27b|g;s|__BASE_URL__|https://router.chifor.me/v1|" "$HERE/pi-models.json.template" | jq -e '.providers.router.api == "openai-completions" and .providers.router.compat.maxTokensField == "max_tokens" and (.providers.router.models[0] | .id == "qwen3.8-27b" and .maxTokens == 49152 and .contextWindow == 262144)' >/dev/null && ok "valid JSON with the limits" || bad "template JSON"
grep -q '"apiKey": "__ROUTER_KEY_CMD__"' "$HERE/pi-models.json.template" && ok "key is a command placeholder" || bad "placeholder"
grep -q '"baseUrl": "__BASE_URL__"' "$HERE/pi-models.json.template" && ok "base URL is a placeholder" || bad "base URL placeholder"
sed "s|__MODEL_ID__|qwen3.8-27b|g" "$HERE/pi-settings.json" | jq -e '.compaction.enabled and .compaction.modelOverrides["router/qwen3.8-27b"].reserveTokens == 77824' >/dev/null && ok "settings: compaction reserve 77824, key follows the model" || bad "settings"

echo "ok run"
run ok
[ "$RC" = 0 ] && grep -q 'outcome=ok' "$T/out-$N/outcome.txt" && ok "exit 0, outcome ok" || bad "ok run rc=$RC"
EXPECT=$(keycmd "$T/key") jq -e '.providers.router.apiKey == env.EXPECT' "$T/out-$N/seen-models.json" >/dev/null && ok "models.json reads the key from its file" || bad "rendered apiKey"
keycmd_reads_key "$T/out-$N/seen-models.json" && ok "the key command yields the key" || bad "key command"
sed "s|__MODEL_ID__|qwen3.8-27b|g" "$HERE/pi-settings.json" | cmp -s - "$T/out-$N/seen-settings.json" && ok "settings.json rendered from the template, nothing else changed" || bad "settings copy"
jq -e '.providers.router.baseUrl == "https://router.chifor.me/v1"' "$T/out-$N/seen-models.json" >/dev/null && ok "default base URL rendered" || bad "default baseUrl"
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

echo "model and router URL parameterised end to end"
run ok QWEN_MODEL=qwen-27b QWEN_ROUTER_URL=http://router.test/v1
if [ "$RC" = 0 ] && grep -q -- '--provider router --model qwen-27b$' "$T/out-$N/seen-args" \
  && jq -e '.providers.router.models[0].id == "qwen-27b" and .providers.router.baseUrl == "http://router.test/v1"' "$T/out-$N/seen-models.json" >/dev/null \
  && jq -e '.compaction.modelOverrides | keys == ["router/qwen-27b"]' "$T/out-$N/seen-settings.json" >/dev/null \
  && grep -q 'model=qwen-27b ' "$T/out-$N/outcome.txt"
then ok "QWEN_MODEL=qwen-27b: --model, models.json id, modelOverrides key and baseUrl all follow (the fake pi checks the match)"; else bad "model/override match rc=$RC"; fi
run ok QWEN_MODEL=qwen-27b QWEN_OUTPUT_TOKEN_MAX=40000
jq -e '.compaction.modelOverrides["router/qwen-27b"].reserveTokens == 69632' "$T/out-$N/seen-settings.json" >/dev/null && ok "the compaction reserve follows the cap under the new key too" || bad "reserve under qwen-27b"
run ok QWEN_MODEL='we"ird\id'
[ "$RC" = 0 ] && jq -e '.providers.router.models[0].id == "we\"ird\\id"' "$T/out-$N/seen-models.json" >/dev/null \
  && jq -e '.compaction.modelOverrides | keys == ["router/we\"ird\\id"]' "$T/out-$N/seen-settings.json" >/dev/null \
  && ok "a model id with a quote and a backslash stays valid JSON" || bad "weird model id rc=$RC"

echo "answer.txt, transcript.log and the outcome line"
run ok QWEN_OUTCOME_TO=stderr
if [ "$RC" = 0 ] && [ "$(cat "$T/out-$N/answer.txt")" = "ANSWER from pi" ] && [ ! -s "$T/out-$N/so" ] \
  && [ "$(cat "$T/out-$N/se")" = "$(cat "$T/out-$N/outcome.txt")" ] \
  && grep -q "^outcome=ok exit=0 model=qwen3.8-27b worktree=$T/wt transcript=$T/out-$N/transcript.log answer=$T/out-$N/answer.txt session=$T/out-$N/session confine=none\$" "$T/out-$N/outcome.txt"
then ok "QWEN_OUTCOME_TO=stderr: stdout empty, outcome line on stderr and in outcome.txt, answer.txt is Pi's stdout"; else bad "stdout contract rc=$RC: $(cat "$T/out-$N/se")"; fi
run ok
[ "$(cat "$T/out-$N/so")" = "$(cat "$T/out-$N/outcome.txt")" ] && [ ! -s "$T/out-$N/se" ] && ok "default: the outcome line is on stdout" || bad "default outcome stream"
! grep -q 'ANSWER from pi' "$T/out-$N/transcript.log" 2>/dev/null && ok "Pi's stdout is not in transcript.log" || bad "answer leaked into the transcript"
run ok QWEN_OUTCOME_TO=nowhere
[ "$RC" = 2 ] && ! started && ok "a bad QWEN_OUTCOME_TO is a usage error" || bad "outcome_to rc=$RC"

echo "harness switch: codex"
mkdir -p "$T/home/.codex"
echo 'model_provider = "x"' > "$T/home/.codex/config.toml"; echo 'profile' > "$T/home/.codex/qwen-27b.config.toml"; echo 'rules' > "$T/home/.codex/AGENTS.md"
echo 'secret' > "$T/home/.codex/auth.json"
run ok QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/home"
if [ "$RC" = 0 ] && grep -q -- "^args=exec -p qwen-27b --skip-git-repo-check -C $(native "$T/wt") -s workspace-write --output-last-message $(native "$T/out-$N/answer.txt") -\$" "$T/out-$N/seen-args" \
  && [ "$(cat "$T/out-$N/answer.txt")" = "ANSWER from codex" ] && [ "$(cat "$T/out-$N/seen-brief")" = "do it" ] \
  && [ "$(sort "$T/out-$N/seen-home-files" | tr '\n' ' ')" = "AGENTS.md config.toml qwen-27b.config.toml " ] && [ ! -e "$(cat "$T/out-$N/seen-home")" ]
then ok "codex exec -p <profile>, private CODEX_HOME with config, profile and AGENTS.md only (deleted after), answer from --output-last-message"; else bad "codex harness rc=$RC: $(cat "$T/out-$N/seen-args" 2>/dev/null)"; fi
[ ! -e "$T/out-$N/seen-models.json" ] && ok "codex harness does not run pi" || bad "pi ran under codex"
run ok QWEN_HARNESS=codex QWEN_MODEL=qwen-27b QWEN_CODEX_PROFILE=other HOME="$T/home"
[ "$RC" = 14 ] && ! started && ok "a missing codex profile is misconfigured (14)" || bad "missing profile rc=$RC"
run fail QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/home"
[ "$RC" = 13 ] && ok "codex failure -> 13" || bad "codex fail rc=$RC"
run hang QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/home" QWEN_NOPROGRESS_S=3 QWEN_TOTAL_DEADLINE_S=50
[ "$RC" = 11 ] && ok "codex harness shares the deadlines (no-progress 11)" || bad "codex no-progress rc=$RC"
run ok QWEN_HARNESS=bogus
[ "$RC" = 2 ] && ! started && ok "an unknown harness is a usage error" || bad "bogus harness rc=$RC"
# Parent-sandbox detection is fail-closed: CODEX_TOOL_CALL_ID + ~/.codex present + a real write into $HOME failing.
mkdir -p "$T/ro555-home/.codex"; cp "$T/home/.codex/"* "$T/ro555-home/.codex/"; chmod 555 "$T/ro555-home/.codex"
run ok QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/ro555-home" CODEX_TOOL_CALL_ID=x
if [ "$RC" = 0 ] && grep -q -- '-s workspace-write' "$T/out-$N/seen-args" && ! grep -q -- 'bypass' "$T/out-$N/seen-args"
then ok "misdetection refused: ~/.codex chmod 555 under a writable \$HOME is not a sandbox (no bypass)"; else bad "chmod 555 .codex rc=$RC"; fi
chmod 755 "$T/ro555-home/.codex"
run ok QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME=/nonexistent-home CODEX_TOOL_CALL_ID=x
[ "$RC" = 14 ] && ! started && ok "misdetection refused: a nonexistent HOME is not a sandbox (no bypass, no run)" || bad "nonexistent HOME rc=$RC"
mkdir -p "$T/fakebw"; printf '#!/bin/sh\nexit 1\n' > "$T/fakebw/bwrap"; chmod +x "$T/fakebw/bwrap"   # a bwrap that cannot start
# The detector: a pure function (fixtures) plus a probe that gathers the real values. Extracted from the script under
# test; there is no way to force it from the environment.
sed -n '/^detect_parent_sandbox()/,/^}/p;/^parent_sandbox_probe()/,/^}/p' "$HERE/run-qwen-agent.sh" > "$T/psb.sh"
# shellcheck disable=SC1091
. "$T/psb.sh"
UID_ID='         0          0 4294967295'; UID_NS='         0       1000          1'
ST_OK=$'Name:\tx\nNoNewPrivs:\t1\nCapEff:\t0000000000000000\n'
printf '%s\n' "$UID_ID" > "$T/uidmap-id"; printf '%s\n' "$UID_NS" > "$T/uidmap-ns"; printf '%s\n' "$UID_ID" "$UID_NS" > "$T/uidmap-two"
printf '%s' "$ST_OK" > "$T/st-ok"; printf '%s' "${ST_OK/NoNewPrivs:	1/NoNewPrivs:	0}" > "$T/st-nnp0"; printf '%s' "${ST_OK/0000000000000000/000001ffffffffff}" > "$T/st-cap"
: > "$T/empty"
chk() { # <want> <label> <uid_map> <status> <root> <home> <dir>
  local w=$1 l=$2; shift 2; local got; got=$(detect_parent_sandbox "$@")
  [ "$got" = "$w" ] && ok "detector: $l -> $w" || bad "detector: $l: got '$got', want $w"
}
chk 1 "all conditions true" "$T/uidmap-ns" "$T/st-ok" "ro,relatime" "ro,nosuid,relatime" "rw,relatime"
chk 1 "extra uid_map line and spaces" "$T/uidmap-two" "$T/st-ok" "ro" "ro" "rw"
chk 0 "identity uid_map (initial user namespace)" "$T/uidmap-id" "$T/st-ok" "ro,relatime" "ro,relatime" "rw,relatime"
chk 0 "empty uid_map" "$T/empty" "$T/st-ok" "ro" "ro" "rw"
chk 0 "missing uid_map" "$T/none" "$T/st-ok" "ro" "ro" "rw"
chk 0 "/ is rw,relatime,errors=remount-ro (not a ro mount)" "$T/uidmap-ns" "$T/st-ok" "rw,relatime,errors=remount-ro" "ro" "rw"
chk 0 "HOME ro but / rw" "$T/uidmap-ns" "$T/st-ok" "rw,relatime" "ro,relatime" "rw,relatime"
chk 0 "/ ro but HOME rw" "$T/uidmap-ns" "$T/st-ok" "ro,relatime" "rw,relatime" "rw,relatime"
chk 0 "/ ro and the worktree ro too" "$T/uidmap-ns" "$T/st-ok" "ro,relatime" "ro,relatime" "ro,relatime"
chk 0 "NoNewPrivs 0" "$T/uidmap-ns" "$T/st-nnp0" "ro" "ro" "rw"
chk 0 "CapEff not empty" "$T/uidmap-ns" "$T/st-cap" "ro" "ro" "rw"
chk 0 "empty mount options (findmnt missing)" "$T/uidmap-ns" "$T/st-ok" "" "" ""
chk 0 "an option merely containing ro (nosuid,errors=remount-ro,xro)" "$T/uidmap-ns" "$T/st-ok" "nosuid,xro,errors=remount-ro" "ro" "rw"

echo "parent-sandbox detection, live"
cat > "$T/probe-live.sh" <<F
. "$T/psb.sh"
parent_sandbox_probe "\$1"
F
mkdir -p "$T/h555"; chmod 555 "$T/h555"
[ "$(HOME="$T/h555" CODEX_TOOL_CALL_ID=x bash "$T/probe-live.sh" "$T/wt")" = 0 ] && ok "live: chmod 555 \$HOME on an rw mount -> 0" || bad "live chmod 555 HOME"
chmod 755 "$T/h555"
[ "$(CODEX_TOOL_CALL_ID=x bash "$T/probe-live.sh" "$T/wt")" = 0 ] && ok "live: an ordinary shell with CODEX_TOOL_CALL_ID set -> 0" || bad "live ordinary shell"
if command -v unshare >/dev/null 2>&1 && unshare -Ur true >/dev/null 2>&1; then
  [ "$(CODEX_TOOL_CALL_ID=x unshare -Ur bash "$T/probe-live.sh" "$T/wt")" = 0 ] && ok "live: unshare -Ur (non-initial userns, no ro mount) -> 0" || bad "live unshare"
else echo "  skip: unshare -Ur is not available here"; fi
if command -v bwrap >/dev/null 2>&1 && bwrap --ro-bind / / --dev /dev --proc /proc --die-with-parent true >/dev/null 2>&1; then
  mkdir -p "$T/home" "$T/tmpx"
  SBX=("$(command -v bwrap)" --ro-bind / / --bind "$T" "$T" --ro-bind "$T/home" "$T/home" --proc /proc --dev /dev --unshare-user --cap-drop ALL)   # the Codex workspace-write shape
  [ "$(env HOME="$T/home" CODEX_TOOL_CALL_ID=x "${SBX[@]}" bash "$T/probe-live.sh" "$T/wt")" = 1 ] && ok "live: CODEX_TOOL_CALL_ID=x inside a bwrap that mimics the Codex sandbox -> 1" \
    || { bad "live bwrap positive: $(env HOME="$T/home" "${SBX[@]}" bash -c 'cat /proc/self/uid_map; grep -E "NoNewPrivs|CapEff" /proc/self/status; findmnt -T / -no VFS-OPTIONS; findmnt -T "$HOME" -no VFS-OPTIONS' 2>&1 | tr '\n' '|')"; }
  [ "$(env HOME="$T/home" "${SBX[@]}" bash "$T/probe-live.sh" "$T/wt")" = 0 ] && ok "live: the same sandbox with CODEX_TOOL_CALL_ID unset -> 0" || bad "live bwrap, no id"
  # end to end inside that sandbox: the codex harness may use the bypass; read-only is refused; Pi required falls back
  RUNPFX=("${SBX[@]}")
  run ok QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/home" CODEX_TOOL_CALL_ID=x TMPDIR="$T/tmpx"
  if [ "$RC" = 0 ] && grep -q -- '--dangerously-bypass-approvals-and-sandbox' "$T/out-$N/seen-args" && grep -q ' confine=parent$' "$T/out-$N/outcome.txt" && grep -q '^confine=parent$' "$T/out-$N/transcript.log"
  then ok "inside the sandbox: codex harness bypass, confine=parent in outcome.txt and transcript.log"; else bad "codex in sandbox rc=$RC: $(cat "$T/out-$N/outcome.txt" 2>/dev/null)"; fi
  xargs_=(-r); run ok QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/home" CODEX_TOOL_CALL_ID=x TMPDIR="$T/tmpx"; xargs_=()
  if [ "$RC" = 14 ] && ! started && grep -q 'read-only cannot be enforced by a nested Codex sandbox; use the pi harness or run without -r' "$T/out-$N/transcript.log"
  then ok "inside the sandbox: codex -r fails closed, exit 14 with the reason"; else bad "codex ro in sandbox rc=$RC"; fi
  xargs_=(-r); run ok HOME="$T/home" CODEX_TOOL_CALL_ID=x TMPDIR="$T/tmpx" QWEN_CONFINE=none; xargs_=()
  grep -q -- '--tools read,grep,find,ls' "$T/out-$N/seen-args" && ok "inside the sandbox: pi read-only (tool allowlist) works" || bad "pi ro in sandbox rc=$RC"
  run ok HOME="$T/home" CODEX_TOOL_CALL_ID=x TMPDIR="$T/tmpx" QWEN_CONFINE=required PATH="$T/fakebw:$PATH"
  if [ "$RC" = 0 ] && grep -q ' confine=parent$' "$T/out-$N/outcome.txt"; then ok "inside the sandbox: required + bwrap cannot start -> runs, confine=parent"; else bad "required in sandbox rc=$RC: $(cat "$T/out-$N/outcome.txt" 2>/dev/null)"; fi
  run ok HOME="$T/home" CODEX_TOOL_CALL_ID=x TMPDIR="$T/tmpx" QWEN_CONFINE=bwrap PATH="$T/fakebw:$PATH"
  [ "$RC" = 14 ] && ! started && ok "inside the sandbox: QWEN_CONFINE=bwrap never accepts the parent (exit 14)" || bad "bwrap mode in sandbox rc=$RC"
  RUNPFX=()
else echo "  skip: bwrap cannot start here: the live positive and the in-sandbox runs need it"; fi
run ok QWEN_CONFINE=required CODEX_TOOL_CALL_ID=x HOME=/nonexistent-home PATH="$T/fakebw:$PATH"
[ "$RC" = 14 ] && ! started && ok "required + bwrap cannot start + a misdetected parent (nonexistent HOME): exit 14" || bad "required misdetected rc=$RC"
run ok QWEN_CONFINE=required PATH="$T/fakebw:$PATH"
[ "$RC" = 14 ] && ! started && ok "required + bwrap cannot start, no Codex parent: exit 14" || bad "required no bwrap rc=$RC"
run ok QWEN_CONFINE=bwrap CODEX_TOOL_CALL_ID=x PATH="$T/fakebw:$PATH"
[ "$RC" = 14 ] && ! started && ok "bwrap (explicit) + bwrap cannot start: exit 14" || bad "explicit bwrap rc=$RC"

echo "codex harness progress: transcript.log growth counts"
cat > "$T/fake-codex-chat" <<'F'
#!/usr/bin/env bash
cat > /dev/null
for i in 1 2 3 4 5 6 7 8; do echo "event $i"; echo "event $i" >&2; sleep 1; done
F
chmod +x "$T/fake-codex-chat"
run ok QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/home" CODEX_BIN="$T/fake-codex-chat" QWEN_NOPROGRESS_S=4 QWEN_NOFILE_S=0 QWEN_TOTAL_DEADLINE_S=60
[ "$RC" = 0 ] && ok "codex writing only events (8+ s > 4 s, no file change) is not no-progress" || bad "codex chatter rc=$RC"
run hang QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/home" QWEN_NOPROGRESS_S=3 QWEN_TOTAL_DEADLINE_S=50
[ "$RC" = 11 ] && ok "control: a silent codex is still no-progress" || bad "silent codex rc=$RC"

echo "missing or empty key -> 14, not 2"
keyargs=(-k "$T/nokey"); run ok
[ "$RC" = 14 ] && grep -q 'outcome=misconfigured' "$T/out-$N/outcome.txt" && ! started && ok "a missing key file: exit 14, pi not started" || bad "missing key rc=$RC"
: > "$T/emptykey"; keyargs=(-k "$T/emptykey"); run ok
[ "$RC" = 14 ] && ! started && ok "an empty key file: exit 14" || bad "empty key rc=$RC"
keyargs=(); run ok
[ "$RC" = 14 ] && ! started && ok "no key source at all: exit 14" || bad "no key rc=$RC"

echo "QWEN_KEY_CMD"
run ok QWEN_KEY_CMD="cat '$T/key'"
if [ "$RC" = 0 ] && EXPECT="!cat '$T/key'" jq -e '.providers.router.apiKey == env.EXPECT' "$T/out-$N/seen-models.json" >/dev/null && ! grep -rq "$SECRET" "$T/out-$N"
then ok "no -k needed: Pi's apiKey is !<cmd>, the key is not in the outputs"; else bad "key cmd rc=$RC"; fi
run ok QWEN_KEY_CMD="exit 3"
[ "$RC" = 14 ] && ! started && grep -q 'key command check failed' "$T/out-$N/transcript.log" && ok "a failing key command: exit 14" || bad "failing key cmd rc=$RC"
run ok QWEN_KEY_CMD="true"
[ "$RC" = 14 ] && ! started && ok "a key command with no output: exit 14" || bad "empty key cmd rc=$RC"
run ok QWEN_KEY_CMD="echo $SECRET; exit 1"
[ "$RC" = 14 ] && ! grep -rq "$SECRET" "$T/out-$N/transcript.log" "$T/out-$N/outcome.txt" "$T/out-$N/so" "$T/out-$N/se" && ok "a failing key command's output is never logged" || bad "failing key cmd leaked"
keyargs=(-k "$T/key")

echo "read-only mode"
run ok; ! grep -q -- '--tools' "$T/out-$N/seen-args" && ok "write mode: no --tools allowlist" || bad "default has --tools"
xargs_=(-r); run ok
grep -q -- '--model qwen3.8-27b --tools read,grep,find,ls$' "$T/out-$N/seen-args" && ok "-r: Pi --tools read,grep,find,ls" || bad "read-only args: $(cat "$T/out-$N/seen-args")"
xargs_=(); run ok QWEN_READONLY=1
grep -q -- '--tools read,grep,find,ls$' "$T/out-$N/seen-args" && ok "QWEN_READONLY=1 is the same" || bad "QWEN_READONLY"
xargs_=(-r); run hang QWEN_NOPROGRESS_S=2 QWEN_TOTAL_DEADLINE_S=5
[ "$RC" = 12 ] && ok "read-only: no-progress is off (ended by the total deadline)" || bad "read-only noprogress rc=$RC"
run ok QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/home"
grep -q -- '-s read-only' "$T/out-$N/seen-args" && ! grep -q -- 'workspace-write\|bypass' "$T/out-$N/seen-args" && ok "codex harness: -s read-only" || bad "codex read-only: $(cat "$T/out-$N/seen-args")"
xargs_=()

echo "no-progress: worktree changes OR session growth"
run session QWEN_NOPROGRESS_S=5 QWEN_NOFILE_S=0 QWEN_TOTAL_DEADLINE_S=60
[ "$RC" = 0 ] && ok "a run that only grows its session (no file changes, 9+ s > 5 s) is not no-progress" || bad "session growth rc=$RC"
run hang QWEN_NOPROGRESS_S=0 QWEN_TOTAL_DEADLINE_S=4
[ "$RC" = 12 ] && ok "QWEN_NOPROGRESS_S=0 disables it" || bad "noprogress=0 rc=$RC"
mkdir -p "$T/wt2/node_modules" "$T/wt2/build"
cat > "$T/fake-pi-build" <<'F'
#!/usr/bin/env bash
cat > /dev/null
for i in 1 2 3 4 5 6 7 8; do echo $i > "$PWD/node_modules/x$i"; echo $i > "$PWD/build/y$i"; sleep 1; done
F
chmod +x "$T/fake-pi-build"
env PI_BIN="$T/fake-pi-build" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 QWEN_NOPROGRESS_S=3 QWEN_TOTAL_DEADLINE_S=50 \
  bash "$HERE/run-qwen-agent.sh" -C "$T/wt2" -p x -k "$T/key" -o "$T/out-prune" >/dev/null 2>&1; RC=$?
[ "$RC" = 11 ] && ok "writes under node_modules/ and build/ are not progress" || bad "prune rc=$RC"
rm -rf "$T/wt2" "$T/fake-pi-build"

run sessloop QWEN_NOPROGRESS_S=30 QWEN_NOFILE_S=4 QWEN_TOTAL_DEADLINE_S=60
if [ "$RC" = 11 ] && grep -q 'outcome=no-progress' "$T/out-$N/outcome.txt" && grep -q 'QWEN_NOFILE_S' "$T/out-$N/transcript.log"
then ok "QWEN_NOFILE_S: a session that keeps growing but never touches the worktree ends as no-progress (11)"; else bad "nofile rc=$RC"; fi
xargs_=(-r); run sessloop QWEN_NOFILE_S=3 QWEN_TOTAL_DEADLINE_S=6; xargs_=()
[ "$RC" = 12 ] && ok "QWEN_NOFILE_S does not apply in read-only mode (the total deadline ends it)" || bad "nofile in read-only rc=$RC"

echo "recursion guard"
run ok QWEN_AGENT_DEPTH=1
[ "$RC" = 2 ] && ! started && grep -q 'nested qwen agent refused' "$T/out-$N/se" && ok "QWEN_AGENT_DEPTH set: exit 2, nothing started" || bad "depth guard rc=$RC"
run ok
[ "$(cat "$T/out-$N/seen-depth")" = 1 ] && ok "the agent runs with QWEN_AGENT_DEPTH=1" || bad "child depth: $(cat "$T/out-$N/seen-depth")"

echo "slots (QWEN_SLOTS, flock)"
if command -v flock >/dev/null 2>&1; then
  SD="$T/slots"; slotpids=()
  for _ in 1 2; do
    N=$((N + 1)); O="$T/out-$N"; mkdir -p "$O"
    env FAKE_MODE=child FAKE_OUT="$O" PI_BIN="$T/fake-pi" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 QWEN_NOPROGRESS_S=50 QWEN_SLOTS=2 QWEN_SLOT_DIR="$SD" \
      bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$T/key" -o "$O/o" >/dev/null 2>&1 &
    slotpids+=($!)
    for _ in $(seq 1 20); do [ -s "$O/child.pid" ] && break; sleep 0.5; done
  done
  run ok QWEN_SLOTS=2 QWEN_SLOT_DIR="$SD"
  [ "$RC" = 15 ] && grep -q 'outcome=busy exit=15' "$T/out-$N/outcome.txt" && ! started && ok "2 slots held: the third run gets 15 (busy, not 10), nothing started" || bad "busy rc=$RC"
  t0=$SECONDS; run ok QWEN_SLOTS=2 QWEN_SLOT_DIR="$SD" QWEN_SLOT_WAIT_S=2; el=$((SECONDS - t0))
  [ "$RC" = 15 ] && [ "$el" -ge 2 ] && [ "$el" -le 10 ] && ! started && ok "QWEN_SLOT_WAIT_S=2: waited ${el}s, then 15" || bad "slot wait rc=$RC after ${el}s"
  [ "$(grep -c '^qwen-agent: waiting up to 2 s for a free slot (2/2 in use)$' "$T/out-$N/se")" = 1 ] && grep -q '^qwen-agent: waiting up to 2 s for a free slot (2/2 in use)$' "$T/out-$N/transcript.log"     && ok "the wait is announced once on stderr and in transcript.log" || bad "wait announcement: $(cat "$T/out-$N/se")"
  N=$((N + 1)); O="$T/out-$N"; mkdir -p "$O"
  env FAKE_MODE=ok FAKE_OUT="$O" PI_BIN="$T/fake-pi" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 QWEN_SLOTS=2 QWEN_SLOT_DIR="$SD" QWEN_SLOT_WAIT_S=40 \
    bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$T/key" -o "$O/o" >/dev/null 2>&1 &
  W3=$!; sleep 2; kill -TERM "${slotpids[0]}" 2>/dev/null; wait "$W3"; RC=$?
  [ "$RC" = 0 ] && [ -e "$O/seen-args" ] && ok "a slot freed within the wait lets the waiting run start and finish" || bad "slot freed in wait rc=$RC"
  run ok QWEN_SLOTS=3 QWEN_SLOT_DIR="$SD"
  [ "$RC" = 0 ] && ok "with 3 slots the same two leave room" || bad "third slot rc=$RC"
  for p in "${slotpids[@]}"; do kill -TERM "$p" 2>/dev/null; done; wait "${slotpids[@]}" 2>/dev/null
  run ok QWEN_SLOTS=2 QWEN_SLOT_DIR="$SD"
  [ "$RC" = 0 ] && ok "slots are free again once the holders end" || bad "slots not released rc=$RC"
  # a stray background process left by the agent must not keep the slot after a normal exit (fd 9 is closed for the agent)
  for h in pi codex; do
    SDL="$T/slots-leak-$h"; HX=(); [ "$h" = codex ] && HX=(QWEN_HARNESS=codex QWEN_MODEL=qwen-27b HOME="$T/home")
    run leak QWEN_SLOTS=1 QWEN_SLOT_DIR="$SDL" ${HX[@]+"${HX[@]}"}; first=$RC; LP=$(cat "$T/out-$N/child.pid")
    if kill -0 "$LP" 2>/dev/null; then
      run ok QWEN_SLOTS=1 QWEN_SLOT_DIR="$SDL" QWEN_SLOT_WAIT_S=3 ${HX[@]+"${HX[@]}"}
      if [ "$first" = 0 ] && [ "$RC" = 0 ] && ! grep -q 'waiting up to' "$T/out-$N/se" && kill -0 "$LP" 2>/dev/null
      then ok "$h harness: a leftover background process (still running) does not keep the slot; the next run gets it with no wait"; else bad "$h slot leak: first=$first second=$RC"; fi
    else bad "$h leak stand-in: the child is not running"; fi
    kill "$LP" 2>/dev/null
  done
else echo "  skip: no flock command (slots are off by default and run unlimited without it)"; fi

echo "bwrap confinement"
OUTSIDE=$(mktemp -d /var/tmp/qwen-outside-XXXXXX 2>/dev/null || true)
if command -v bwrap >/dev/null 2>&1 && bwrap --ro-bind / / --dev /dev --proc /proc --die-with-parent true >/dev/null 2>&1 && [ -n "$OUTSIDE" ] && [ -d "$OUTSIDE" ]; then
  rm -f "$T/wt/inside.txt"
  run confine QWEN_CONFINE=bwrap FAKE_OUTSIDE="$OUTSIDE"
  if [ "$RC" = 0 ] && [ "$(cat "$T/out-$N/outside-result")" = blocked ] && [ ! -e "$OUTSIDE/f" ] && [ -f "$T/wt/inside.txt" ]
  then ok "bwrap: a write outside the worktree fails, a write inside works"; else bad "bwrap confine rc=$RC outside=$(cat "$T/out-$N/outside-result" 2>/dev/null)"; fi
  rm -f "$T/wt/inside.txt"
  run confine QWEN_CONFINE=none FAKE_OUTSIDE="$OUTSIDE"
  [ "$(cat "$T/out-$N/outside-result")" = written ] && ok "control: QWEN_CONFINE=none can write outside" || bad "control did not write"
  rm -f "$OUTSIDE/f" "$T/wt/inside.txt"
  run confine QWEN_CONFINE=auto FAKE_OUTSIDE="$OUTSIDE"
  [ "$(cat "$T/out-$N/outside-result")" = blocked ] && ok "auto picks bwrap on Linux" || bad "auto did not confine"
  run confine QWEN_CONFINE=auto CODEX_TOOL_CALL_ID=x HOME=/nonexistent-home FAKE_OUTSIDE="$OUTSIDE"
  [ "$(cat "$T/out-$N/outside-result")" = blocked ] && ok "auto: a misdetected Codex parent (nonexistent HOME) is not trusted, bwrap still confines" || bad "auto in a misdetected parent"
  rm -f "$OUTSIDE/f" "$T/wt/inside.txt"
  run confine QWEN_CONFINE=required FAKE_OUTSIDE="$OUTSIDE"
  [ "$RC" = 0 ] && [ "$(cat "$T/out-$N/outside-result")" = blocked ] && ok "required: bwrap confines outside a Codex parent" || bad "required rc=$RC"
  rm -f "$OUTSIDE/f" "$T/wt/inside.txt"
  run confine QWEN_CONFINE=required CODEX_TOOL_CALL_ID=x HOME=/nonexistent-home FAKE_OUTSIDE="$OUTSIDE"
  [ "$RC" = 0 ] && [ "$(cat "$T/out-$N/outside-result")" = blocked ] && ok "required: bwrap is tried first, even with CODEX_TOOL_CALL_ID set" || bad "required in a Codex parent rc=$RC"
  rm -f "$OUTSIDE/f" "$T/wt/inside.txt"
  # git worktree under bwrap: the repository lies outside the worktree, so its git dir and common dir must be writable
  if command -v git >/dev/null 2>&1; then
    G="$OUTSIDE/g"; mkdir -p "$G/repo" && git -C "$G/repo" init -q && git -C "$G/repo" -c user.name=t -c user.email=t@t commit -q --allow-empty -m base \
      && git -C "$G/repo" worktree add -q -b wtb "$G/wtree"
    WT="$G/wtree" run commit QWEN_CONFINE=bwrap FAKE_OUTSIDE="$OUTSIDE"
    if [ "$RC" = 0 ] && [ "$(git -C "$G/repo" log -1 --format=%s wtb)" = viabwrap ]; then ok "bwrap + git worktree: commit in the worktree works"; else bad "git worktree commit rc=$RC: $(cat "$T/out-$N/commit-out" 2>/dev/null)"; fi
    WT="$G/wtree" run gitprobe QWEN_CONFINE=bwrap FAKE_GD="$G/repo/.git"
    exp=$(printf 'hooks=blocked\nconfig=blocked\ninfo=blocked')
    if [ "$RC" = 0 ] && [ "$(cat "$T/out-$N/gitprobe")" = "$exp" ] && [ -f "$G/wtree/g.txt" ] && ! [ -e "$G/repo/.git/hooks/pre-commit" ] \
      && [ "$(git -C "$G/repo" log -1 --format=%s wtb)" = viabwrap ] && [ "$(git -C "$G/repo" show --stat --format=%s wtb | grep -c g.txt)" = 1 ]
    then ok "bwrap + git worktree: hooks, config and info of the main repo are read-only, commit still works"; else bad "git ro overlays rc=$RC: $(tr '\n' ' ' < "$T/out-$N/gitprobe" 2>/dev/null) $(cat "$T/out-$N/commit-out" 2>/dev/null)"; fi
  else echo "  skip: no git"; fi
  run child QWEN_CONFINE=bwrap QWEN_NOPROGRESS_S=50 QWEN_TOTAL_DEADLINE_S=3
  if [ "$RC" = 12 ] && gone "$T/out-$N/child.pid"; then ok "bwrap: the agent tree is still killed at the deadline"; else bad "bwrap deadline rc=$RC"; fi
  run ok QWEN_CONFINE=sometimes
  [ "$RC" = 2 ] && ok "a bad QWEN_CONFINE is a usage error" || bad "bad confine rc=$RC"
else
  echo "  skip: bwrap is absent or cannot start here (needs user namespaces: privileged container or a normal Linux host)"
  run ok QWEN_CONFINE=sometimes
  [ "$RC" = 2 ] && ok "a bad QWEN_CONFINE is a usage error" || bad "bad confine rc=$RC"
fi
[ -n "$OUTSIDE" ] && rm -rf "$OUTSIDE"
if ! command -v bwrap >/dev/null 2>&1; then
  run ok QWEN_CONFINE=bwrap
  [ "$RC" = 14 ] && ! started && ok "QWEN_CONFINE=bwrap without bwrap: exit 14, not a silent downgrade" || bad "bwrap missing rc=$RC"
  run ok QWEN_CONFINE=required
  [ "$RC" = 14 ] && ! started && ok "QWEN_CONFINE=required without bwrap: exit 14" || bad "required missing rc=$RC"
  run ok QWEN_CONFINE=auto
  [ "$RC" = 0 ] && ok "QWEN_CONFINE=auto without bwrap: runs unconfined" || bad "auto without bwrap rc=$RC"
fi

echo "probe (fake HTTP server; it records only whether Authorization was sent, the request body, and the request count)"
cat > "$T/srv.js" <<'JS'
const http = require('http'), fs = require('fs');
const [mode, portFile, authFile, bodyFile, countFile] = process.argv.slice(2);
let n = 0;
const s = http.createServer((req, res) => {
  fs.writeFileSync(authFile, req.headers.authorization ? 'present' : 'absent');
  fs.writeFileSync(countFile, String(++n));
  const hit = n;
  let body = '';
  req.on('data', (d) => { body += d; });
  req.on('end', () => {
    fs.writeFileSync(bodyFile, body);
    const send = (c, b, h) => { res.writeHead(c, Object.assign({ 'Content-Type': 'application/json' }, h || {})); res.end(b); };
    if (mode === 'hang') return;   // never answers: the probe timeout must end it
    if (mode === '503') send(503, '{"error":"down"}');
    else if (mode === '429') send(429, '{"error":"busy"}', { 'Retry-After': '1' });
    else if (mode === '429once') { if (hit === 1) send(429, '{"error":"busy"}', { 'Retry-After': '1' }); else send(200, '{"choices":[]}'); }
    else if (mode === 'cap') send(200, '{"error":{"code":"CAPACITY_UNAVAILABLE"}}');
    else if (mode === '401') send(401, '{"error":"bad key"}');
    else send(200, '{"choices":[]}');
  });
});
s.listen(0, '127.0.0.1', () => fs.writeFileSync(portFile, String(s.address().port)));
JS
PROBE_ENV=()
probe() { # <server mode> <expected exit> <expected outcome>  (PROBE_ENV: extra env for the recipe)
  local pf="$T/port-$1" af="$T/auth-$1" po="$T/pout-$1" sp; rm -f "$pf" "$af"; rm -rf "$po"; mkdir -p "$po"
  ( cd "$T" && exec node srv.js "$1" "port-$1" "auth-$1" "body-$1" "count-$1" ) & sp=$!
  for _ in $(seq 1 40); do [ -s "$pf" ] && break; sleep 0.25; done
  env FAKE_MODE=ok FAKE_OUT="$po" PI_BIN="$T/fake-pi" QWEN_ROUTER_URL="http://127.0.0.1:$(cat "$pf")/v1" \
    QWEN_POLL_S=1 ${PROBE_ENV[@]+"${PROBE_ENV[@]}"} bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x ${keyargs[@]+"${keyargs[@]}"} -o "$po" >/dev/null 2>&1
  RC=$?; kill "$sp" 2>/dev/null
  if [ "$RC" = "$2" ] && grep -q "outcome=$3" "$po/outcome.txt" && [ "$(cat "$af")" = present ] && ! grep -rq "$SECRET" "$po"
  then ok "$1 -> $3 ($2), Authorization sent, key not logged"; else bad "probe $1: rc=$RC want $2/$3"; fi
}
probe 503 10 unavailable
probe 429 10 unavailable
[ "$(cat "$T/count-429")" = 2 ] && ok "429 twice: retried exactly once, then unavailable (10)" || bad "429 request count $(cat "$T/count-429")"
grep -q 'retrying once after 1s' "$T/pout-429/transcript.log" && ok "the retry honoured Retry-After (1 s)" || bad "retry-after not honoured"
probe 429once 0 ok
[ "$(cat "$T/count-429once")" = 2 ] && ok "429 then 200: one retry, run proceeds (exit 0)" || bad "429once count $(cat "$T/count-429once")"
PROBE_ENV=(QWEN_PROBE_TIMEOUT_S=1)
probe hang 10 unavailable
PROBE_ENV=()
grep -q 'probe: HTTP 000' "$T/pout-hang/transcript.log" && ok "a probe that gets no answer within QWEN_PROBE_TIMEOUT_S is unavailable" || bad "probe timeout transcript"
probe cap 10 unavailable
probe 401 14 misconfigured
if grep -q 'bad key' "$T/pout-401/transcript.log"; then ok "401 body is in transcript.log"; else bad "401 body missing"; fi
probe 200 0 ok
PROBE_ENV=(QWEN_MODEL=qwen-27b)
probe 200 0 ok
jq -e '.model == "qwen-27b" and .max_tokens == 1' "$T/body-200" >/dev/null && ok "the probe asks for QWEN_MODEL" || bad "probe model: $(cat "$T/body-200")"
PROBE_ENV=(QWEN_KEY_CMD="cat '$T/key'"); keyargs=()
probe 200 0 ok
PROBE_ENV=(); keyargs=(-k "$T/key")
mkdir -p "$T/tmp1"
PROBE_ENV=(TMPDIR="$T/tmp1")
probe 401 14 misconfigured
probe 200 0 ok
PROBE_ENV=()
[ -z "$(ls -A "$T/tmp1")" ] && ok "no header file or config dir is left behind (misconfigured and ok exits)" || bad "left behind: $(ls -A "$T/tmp1")"
mkdir -p "$T/out-u"
env PI_BIN="$T/fake-pi" QWEN_ROUTER_URL=http://127.0.0.1:9/v1 bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$T/key" -o "$T/out-u" >/dev/null 2>&1
RC=$?
if [ "$RC" = 10 ] && grep -q 'outcome=unavailable' "$T/out-u/outcome.txt"; then ok "connection error -> unavailable (10)"; else bad "connection error rc=$RC"; fi

echo "installer"
bash "$HERE/install.sh" --dest "$T/inst" >/dev/null && bash "$HERE/install.sh" --dest "$T/inst" | grep -c unchanged | grep -q 4 && ok "idempotent" || bad "installer"

[ "$FAILS" = 0 ] && echo "ALL PASSED" || { echo "$FAILS FAILED"; exit 1; }
