#!/usr/bin/env bash
# test-local-agent.sh: the dev_worker `local-agent` shim (files/local-agent) against a stub recipe.
#
# The shim reads /etc/qwen-agent.env and /opt/qwen-pi/recipe, and has NO override for either (an override would let a
# caller loosen QWEN_CONFINE). So the test runs a COPY with those two paths rewritten to a temp dir, and checks:
#   - it parses (bash -n), and so does qwen-pi-bin;
#   - every setting reaches the recipe as the env the recipe reads, and the args pass through (-C, -r, the task);
#   - stdout is exactly answer.txt, the exit code passes through, stderr has the one summary line;
#   - usage and an unknown model exit 2; a nested call (QWEN_AGENT_DEPTH set) exits 2 without running the recipe;
#   - a caller's own QWEN_CONFINE cannot loosen the configured one.
#   - runs and slots share ONE per-user state dir (0700), whatever the caller's XDG_STATE_HOME or QWEN_SLOT_DIR;
#     a state dir that is a symlink is refused with 14 before the recipe runs.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
files="$here/../files"
fail=0
ok() { echo "ok   $1"; }
no() { echo "FAIL $1"; fail=1; }

bash -n "$files/local-agent" && ok "local-agent parses" || no "local-agent parses"
sh -n "$files/qwen-pi-bin" && ok "qwen-pi-bin parses" || no "qwen-pi-bin parses"

t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT
mkdir -p "$t/recipe" "$t/work" "$t/home"
cat > "$t/qwen-agent.env" <<'EOF'
QWEN_HARNESS=pi
QWEN_SLOTS=3
QWEN_SLOT_WAIT_S=7
QWEN_TOTAL_DEADLINE_S=111
QWEN_NOPROGRESS_S=22
QWEN_CONFINE=required
EOF
cat > "$t/recipe/run-qwen-agent.sh" <<'EOF'
#!/usr/bin/env bash
# stub recipe: record env and args, write the outputs the shim reads, exit $STUB_RC
out=""; prev=""
for a in "$@"; do [ "$prev" = "-o" ] && out=$a; prev=$a; done
env | grep -E '^(QWEN_|PI_BIN=)' | sort > "$STUB_LOG.env"
printf '%s\n' "$@" > "$STUB_LOG.args"
printf 'the answer\n' > "$out/answer.txt"
echo "outcome=done exit=$STUB_RC confine=bwrap" > "$out/outcome.txt"
exit "$STUB_RC"
EOF
chmod +x "$t/recipe/run-qwen-agent.sh"
sed -e "s#/etc/qwen-agent.env#$t/qwen-agent.env#g" -e "s#QWEN_RECIPE_DIR=/opt/qwen-pi/recipe#QWEN_RECIPE_DIR=$t/recipe#" \
  -e "s#^state=/tmp/qwen-agent-.*#state=$t/state#" "$files/local-agent" > "$t/local-agent"
chmod +x "$t/local-agent"
grep -q "$t/qwen-agent.env" "$t/local-agent" && grep -q "QWEN_RECIPE_DIR=$t/recipe" "$t/local-agent" \
  && grep -qx "state=$t/state" "$t/local-agent" \
  && ok "test copy rewired" || no "test copy rewired (the shim's paths changed: update this test)"

run() { env -u QWEN_AGENT_DEPTH HOME="$t/home" STUB_LOG="$t/log" "$@"; }

out=$(cd "$t/work" && run STUB_RC=0 QWEN_CONFINE=none XDG_STATE_HOME="$t/xdg" QWEN_SLOT_DIR="$t/elsewhere" \
  "$t/local-agent" qwen-27b -r -C "$t/work" "do the thing" 2>"$t/err")
rc=$?
[ "$rc" = 0 ] && ok "exit 0 passes through" || no "exit 0 passes through (got $rc)"
[ "$out" = "the answer" ] && ok "stdout is exactly the answer" || no "stdout is exactly the answer (got '$out')"
grep -q "local-agent: model qwen-27b, harness pi, exit 0, outcome done" "$t/err" && ok "stderr summary line" \
  || no "stderr summary line: $(cat "$t/err")"
for kv in QWEN_HARNESS=pi QWEN_SLOTS=3 QWEN_SLOT_WAIT_S=7 QWEN_TOTAL_DEADLINE_S=111 QWEN_NOPROGRESS_S=22 \
          QWEN_CONFINE=required QWEN_MODEL=qwen-27b QWEN_OUTCOME_TO=stderr PI_BIN=/opt/qwen-pi/current/bin/pi \
          "QWEN_SLOT_DIR=$t/state/slots"; do
  grep -qx "$kv" "$t/log.env" && ok "recipe env $kv" || no "recipe env $kv (got: $(tr '\n' ' ' < "$t/log.env"))"
done
grep -qx -- "-r" "$t/log.args" && grep -qx "do the thing" "$t/log.args" && grep -qx "$t/work" "$t/log.args" \
  && ok "args pass through (-r, -C dir, task)" || no "args pass through: $(tr '\n' ' ' < "$t/log.args")"

odir=$(awk 'p=="-o"{print; exit} {p=$0}' "$t/log.args")
case "$odir" in "$t/state/runs/qwen-27b-"*) [ -d "$odir" ] && ok "run dir in the shared state dir" \
  || no "run dir missing: $odir" ;; *) no "run dir in the shared state dir (got '$odir')" ;; esac
[ -d "$t/state/slots" ] && [ "$(stat -c %a "$t/state")" = 700 ] && [ ! -e "$t/xdg" ] && [ ! -e "$t/elsewhere" ] \
  && ok "state dir 0700 with slots; caller's XDG_STATE_HOME and QWEN_SLOT_DIR ignored" \
  || no "state dir: $(stat -c %a "$t/state" 2>&1); xdg/elsewhere created: $(ls -d "$t/xdg" "$t/elsewhere" 2>/dev/null)"

mkdir -p "$t/real"; ln -s "$t/real" "$t/squat"
sed "s#^state=.*#state=$t/squat#" "$t/local-agent" > "$t/local-agent-squat"; chmod +x "$t/local-agent-squat"
rm -f "$t/log.args"
(cd "$t/work" && run STUB_RC=0 "$t/local-agent-squat" qwen-27b "x" >/dev/null 2>&1); rc=$?
[ "$rc" = 14 ] && [ ! -e "$t/log.args" ] && ok "a symlinked state dir is refused with 14 before the recipe" \
  || no "symlinked state dir (rc $rc)"

(cd "$t/work" && run STUB_RC=13 "$t/local-agent" qwen-27b "x" >/dev/null 2>&1); rc=$?
[ "$rc" = 13 ] && ok "a failure exit passes through (13)" || no "a failure exit passes through (got $rc)"

(run STUB_RC=0 "$t/local-agent" qwen-27b >/dev/null 2>&1); rc=$?
[ "$rc" = 2 ] && ok "usage: missing task exits 2" || no "usage: missing task exits 2 (got $rc)"
(run STUB_RC=0 "$t/local-agent" flash-next "x" >/dev/null 2>&1); rc=$?
[ "$rc" = 2 ] && ok "unknown or retired model exits 2" || no "unknown or retired model exits 2 (got $rc)"

rm -f "$t/log.args"
(cd "$t/work" && HOME="$t/home" STUB_LOG="$t/log" STUB_RC=0 QWEN_AGENT_DEPTH=1 "$t/local-agent" qwen-27b "x" >/dev/null 2>&1); rc=$?
[ "$rc" = 2 ] && [ ! -e "$t/log.args" ] && ok "nested call refused before the recipe" || no "nested call refused (rc $rc)"

[ "$fail" = 0 ] && echo "ALL PASSED" || { echo "FAILED"; exit 1; }
