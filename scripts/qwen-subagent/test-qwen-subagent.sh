#!/usr/bin/env bash
# Tests for the qwen-subagent helper, with a fake opencode (no network, no key). Needs bash, jq, sed, find.
#   bash scripts/qwen-subagent/test-qwen-subagent.sh
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
T=$(mktemp -d "${TMPDIR:-/tmp}/qwen-test-XXXXXX"); trap 'rm -rf "$T"' EXIT
FAILS=0
ok() { echo "  ok: $1"; }
bad() { echo "  FAIL: $1"; FAILS=$((FAILS + 1)); }
SECRET="sk-test-SECRET-123"
printf '%s\n' "$SECRET" > "$T/key"
mkdir -p "$T/wt"

# fake opencode: prints the config it was given, then behaves per FAKE_MODE
cat > "$T/fake-opencode" <<'F'
#!/usr/bin/env bash
cp "$OPENCODE_CONFIG" "${FAKE_OUT:?}/seen-config.json"
echo "cap=$OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX args=$*" > "${FAKE_OUT}/seen-args"
case "$FAKE_MODE" in
  ok) echo done > "$PWD/result.txt" ;;
  hang) sleep 60 ;;
  work) for i in 1 2 3 4 5 6 7 8; do echo $i > "$PWD/f$i.txt"; sleep 1; done; sleep 60 ;;
  fail) exit 3 ;;
esac
F
chmod +x "$T/fake-opencode"

run() { # <mode> [extra env as VAR=val ...]; sets RC, out dir $T/out-N
  local mode=$1; shift; N=$((${N:-0} + 1)); O="$T/out-$N"; mkdir -p "$O"
  env FAKE_MODE="$mode" FAKE_OUT="$O" OPENCODE_BIN="$T/fake-opencode" QWEN_SKIP_PROBE=1 QWEN_POLL_S=1 "$@" \
    bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p "do it" -k "$T/key" -o "$O" >"$O/stdout" 2>&1
  RC=$?
}

echo "template"
sed "s|__ROUTER_KEY_FILE__|/x/key|" "$HERE/opencode.json.template" | jq -e '.provider.router.models["qwen3.8-27b"].limit.output == 49152 and .provider.router.models["qwen3.8-27b"].limit.context == 245760' >/dev/null && ok "valid JSON with the limits" || bad "template JSON"
grep -q '{file:__ROUTER_KEY_FILE__}' "$HERE/opencode.json.template" && ok "key is a {file:} placeholder" || bad "placeholder"

echo "ok run"
run ok
[ "$RC" = 0 ] && grep -q 'outcome=ok' "$T/out-$N/outcome.txt" && ok "exit 0, outcome ok" || bad "ok run rc=$RC"
jq -e '.provider.router.options.apiKey == "{file:'"$T/key"'}"' "$T/out-$N/seen-config.json" >/dev/null && ok "rendered config references the key file" || bad "rendered apiKey"
! grep -rq "$SECRET" "$T/out-$N" && ok "key not in outputs or config" || bad "key leaked"
grep -q 'cap=49152 args=run --model router/qwen3.8-27b' "$T/out-$N/seen-args" && ok "env cap and model passed" || bad "args"

echo "failed run"
run fail
[ "$RC" = 13 ] && ok "exit 13" || bad "fail rc=$RC"

echo "no-progress deadline"
run hang QWEN_NOPROGRESS_S=3 QWEN_TOTAL_DEADLINE_S=50
[ "$RC" = 11 ] && grep -q 'outcome=no-progress' "$T/out-$N/outcome.txt" && ok "killed with no-progress" || bad "no-progress rc=$RC"

echo "total deadline (progress keeps resetting no-progress)"
run work QWEN_NOPROGRESS_S=30 QWEN_TOTAL_DEADLINE_S=4
[ "$RC" = 12 ] && ok "killed at the total deadline" || bad "deadline rc=$RC"

echo "unavailable"
mkdir -p "$T/out-u"
env OPENCODE_BIN="$T/fake-opencode" QWEN_ROUTER_URL=http://127.0.0.1:9/v1 bash "$HERE/run-qwen-agent.sh" -C "$T/wt" -p x -k "$T/key" -o "$T/out-u" >/dev/null 2>&1
RC=$?
[ "$RC" = 10 ] && grep -q 'outcome=unavailable' "$T/out-u/outcome.txt" && ok "connection error -> exit 10" || bad "unavailable rc=$RC"

echo "installer"
bash "$HERE/install.sh" --dest "$T/inst" >/dev/null && bash "$HERE/install.sh" --dest "$T/inst" | grep -c unchanged | grep -q 3 && ok "idempotent" || bad "installer"

[ "$FAILS" = 0 ] && echo "ALL PASSED" || { echo "$FAILS FAILED"; exit 1; }
