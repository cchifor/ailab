#!/usr/bin/env bash
# Test for tasks/pi.yml (`pi` on PATH and each user's Pi on the LLM router; owner, 2026-12-31).
#
# Converges the role's REAL pi.yml through ansible-playbook into temporary homes (a throwaway role holding that task file,
# the role defaults and templates/pi-command.j2; owner/group stripped, since the per-user accounts do not exist here),
# against a fake runtime whose bin/pi is the REAL files/qwen-pi-bin and whose node prints its arguments. Checks:
#   1. the command runs the runtime's bin/pi with the caller's arguments, and resolves the release; a symlink to bin/pi
#      does not (why the command is a wrapper);
#   2. on: models.json gets the router provider (the codex model, the Responses API, the key COMMAND, no literal key)
#      beside the user's own provider, unchanged; settings.json gets the three defaults beside the user's own settings;
#      files 0600, directories 0700; a user with no ~/.pi gets both files; nothing of a user's own files (a literal key
#      in its provider, a value in its settings) reaches the output, as text or as slurp's base64, at -vvv, in a run
#      that only reads them, one that rewrites both (on) and one that removes the role's part (off);
#   3. the second run reports changed=0; so does a run after Pi rewrote both files in its own key order and indent;
#   4. a defaultModel the user changed is pinned back (as codex's `model`); a thinking level Pi lacks is left unmanaged;
#   5. --check changes nothing;
#   6. a file that is not a JSON object (not JSON, a list, `providers` not an object) stops the run, named, without its
#      content (as text or base64) in the output;
#   7. a default model Pi would not list is refused;
#   8. off (pi off, or the router off): the command, the provider and the two defaults naming it go; the user's own
#      provider and settings stay; the next run reports changed=0.
#
# Linux only. Needs ansible-playbook and python3 with PyYAML (CI: the converge step's venv,
# .gitea/workflows/dev-worker-scripts.yaml); a missing one FAILS the suite, it never skips.
# Usage: bash ansible/roles/dev_worker/tests/test-pi-command.sh   (exit 0 = pass)
set -uo pipefail
ROLE="$(cd "$(dirname "$0")/.." && pwd)"
command -v ansible-playbook >/dev/null 2>&1 || { echo "FATAL: ansible-playbook not found"; exit 2; }
python3 -c 'import yaml' 2>/dev/null || { echo "FATAL: python3 with PyYAML is needed"; exit 2; }
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
fails=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; fails=$((fails + 1)); [ -z "${2:-}" ] || printf '    %s\n' "$2"; }
H="$T/home"   # has its own provider (with a literal key) and its own settings
H2="$T/home2" # has no ~/.pi at all
CMD="$T/bin/pi"
SECRET="sk-FIXTURE-$RANDOM$RANDOM-not-a-real-key"
MODEL="$(python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["dev_worker_codex_model"])' "$ROLE/defaults/main.yml")"
EFFORT="$(python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["dev_worker_codex_reasoning_effort"])' "$ROLE/defaults/main.yml")"
PROVIDER="$(python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["dev_worker_codex_router_provider"])' "$ROLE/defaults/main.yml")"

# ---- a fake runtime: the real bin/pi wrapper, a node that prints what it was asked to run ------------------------
R="$T/qwen-pi"
mkdir -p "$R/releases/r1/bin" "$R/releases/r1/node/bin" "$T/bin"
cp "$ROLE/files/qwen-pi-bin" "$R/releases/r1/bin/pi"
printf '%s\n' '#!/bin/sh' 'echo "node=$0"' 'echo "args=$*"' >"$R/releases/r1/node/bin/node"
chmod 755 "$R/releases/r1/bin/pi" "$R/releases/r1/node/bin/node"
ln -s "$R/releases/r1" "$R/current"

# ---- the throwaway role and play ----------------------------------------------------------------------------------
mkdir -p "$T/roles/dev_worker/tasks" "$T/roles/dev_worker/defaults" "$T/roles/dev_worker/templates"
cp "$ROLE/defaults/main.yml" "$T/roles/dev_worker/defaults/main.yml"
cp "$ROLE/templates/pi-command.j2" "$T/roles/dev_worker/templates/"
python3 - "$ROLE/tasks/pi.yml" "$T/roles/dev_worker/tasks/main.yml" <<'PY'
import sys, yaml
tasks = yaml.safe_load(open(sys.argv[1]))
for t in tasks:
    for v in t.values():
        if isinstance(v, dict):
            for drop in ("owner", "group"):
                v.pop(drop, None)
yaml.safe_dump(tasks, open(sys.argv[2], "w"), sort_keys=False)
PY
cat >"$T/play.yml" <<EOF
- hosts: localhost
  connection: local
  gather_facts: false
  vars:
    dev_worker_users: [{name: tester, home: "$H"}, {name: tester2, home: "$H2"}]
    dev_worker_pi_command: "$CMD"
    dev_worker_qwen_pi_root: "$R"
    dev_worker_codex_router_enabled: true
  roles: [dev_worker]
EOF
run() { ANSIBLE_ROLES_PATH="$T/roles" ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=0 ANSIBLE_INVENTORY_UNPARSED_WARNING=0 \
	ansible-playbook -i localhost, "$T/play.yml" "$@" 2>&1; }
changed() { sed -n 's/^localhost[[:space:]]*:.*[[:space:]]changed=\([0-9][0-9]*\)[[:space:]].*/\1/p' <<<"$1" | tail -1; }
failed() { sed -n 's/^localhost[[:space:]]*:.*[[:space:]]failed=\([0-9][0-9]*\)[[:space:]].*/\1/p' <<<"$1" | tail -1; }
mode() { stat -c '%a' "$1" 2>/dev/null; }
# check <what> <python body using m (models.json), s (settings.json) of $H, m2/s2 of $H2>: prints ok or the problem
check() {
	python3 - "$H" "$H2" "$MODEL" "$EFFORT" "$PROVIDER" "$SECRET" <<PY
import json, os, sys
h, h2, model, effort, provider, secret = sys.argv[1:]
def load(p):
    return json.load(open(p)) if os.path.exists(p) else None
m, s = load(h + "/.pi/agent/models.json"), load(h + "/.pi/agent/settings.json")
m2, s2 = load(h2 + "/.pi/agent/models.json"), load(h2 + "/.pi/agent/settings.json")
problems = []
$2
print("ok" if not problems else "; ".join(problems))
PY
}

# ---- fixtures: tester's own provider (a literal key, as Pi allows) and own settings -----------------------------
mkdir -p "$H/.pi/agent" "$H2"
cat >"$H/.pi/agent/models.json" <<EOF
{"providers": {"mine": {"baseUrl": "https://example.invalid/v1", "api": "openai-completions", "apiKey": "$SECRET",
 "models": [{"id": "my-model"}]}}}
EOF
cat >"$H/.pi/agent/settings.json" <<EOF
{"theme": "dark", "defaultProvider": "mine", "defaultModel": "my-model", "quietStartup": true, "note": "$SECRET"}
EOF
chmod 644 "$H/.pi/agent/models.json" "$H/.pi/agent/settings.json"

# ---- 1. the command ---------------------------------------------------------------------------------------------
out="$(run)"
if [ "$(failed "$out")" = 0 ] && [ -x "$CMD" ]; then ok "on: the converge passes and writes the command"
else bad "on: converge" "$(tail -30 <<<"$out")"; fi
got="$("$CMD" --version a 'b c' 2>&1)"
want_node="node=$R/releases/r1/node/bin/node"
want_args="args=$R/releases/r1/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js --version a b c"
if grep -qxF "$want_node" <<<"$got" && grep -qxF "$want_args" <<<"$got"; then
	ok "the command runs the runtime's bin/pi on the release's own node, with the caller's arguments"
else bad "the command" "$got"; fi
ln -s "$R/current/bin/pi" "$T/bin/pi-link"
if ! "$T/bin/pi-link" --version >/dev/null 2>&1; then ok "a symlink to bin/pi would not find the release (why it is a wrapper)"
else bad "a symlink to bin/pi unexpectedly works: the wrapper may be unnecessary"; fi

# ---- 2. the provider and the defaults ---------------------------------------------------------------------------
r="$(check provider '
for name, mm in (("tester", m), ("tester2", m2)):
    if not mm:
        problems.append(name + ": no models.json"); continue
    p = mm["providers"].get(provider)
    want = {"name", "baseUrl", "api", "apiKey", "models"}
    if not p or set(p) != want:
        problems.append("%s: provider keys %s" % (name, sorted(p or {}))); continue
    if p["baseUrl"] != "https://router.chifor.me/v1" or p["api"] != "openai-responses":
        problems.append(name + ": baseUrl/api " + p["baseUrl"] + " " + p["api"])
    if p["apiKey"] != "!/usr/local/bin/codex-router-key":
        problems.append(name + ": apiKey is not the router-key helper command")
    ids = [x["id"] for x in p["models"]]
    if ids != [model]:
        problems.append("%s: models %s" % (name, ids))
    x = p["models"][0]
    if (x["contextWindow"], x["maxTokens"], x["reasoning"], x["input"]) != (272000, 128000, True, ["text", "image"]):
        problems.append(name + ": model metadata")
    if x["thinkingLevelMap"] != {"off": None, "minimal": "low", "xhigh": "xhigh", "max": "max"}:
        problems.append(name + ": thinkingLevelMap %s" % x["thinkingLevelMap"])
mine = m["providers"].get("mine") if m else None
if not mine or mine.get("apiKey") != secret or mine.get("models") != [{"id": "my-model"}]:
    problems.append("tester: own provider changed")
for name, ss in (("tester", s), ("tester2", s2)):
    if not ss or (ss.get("defaultProvider"), ss.get("defaultModel"), ss.get("defaultThinkingLevel")) != (provider, model, effort):
        problems.append("%s: defaults %s" % (name, ss))
if s and (s.get("theme"), s.get("quietStartup")) != ("dark", True):
    problems.append("tester: own settings changed")
')"
[ "$r" = ok ] && ok "on: the router provider and the pinned defaults; the user's own provider and settings unchanged" \
	|| bad "on: provider/defaults" "$r"
modes="$(mode "$H/.pi") $(mode "$H/.pi/agent") $(mode "$H/.pi/agent/models.json") $(mode "$H/.pi/agent/settings.json") $(mode "$H2/.pi/agent/models.json")"
[ "$modes" = "700 700 600 600 600" ] && ok "modes: directories 0700, files 0600" || bad "modes" "$modes"
# Leaked how? As text, or as slurp's base64 of a file (a failed or verbose loop prints its item whole). The base64 is
# taken before the run, so a write run is checked against the content it read.
b64() { base64 -w0 <"$1"; }
leaks() { # <output> <base64 of a file>...: prints what leaked, nothing when nothing did
	local o="$1" b; shift
	grep -qF "$SECRET" <<<"$o" && echo "the key as text"
	for b in "$@"; do [ -n "$b" ] && grep -qF "$b" <<<"$o" && echo "a file as base64 (${b:0:16}...)"; done
}

# ---- 3. idempotence, also after Pi rewrote the files in its own order ----------------------------------------------
out="$(run)"
c="$(changed "$out")"; [ "$c" = 0 ] && ok "second run: changed=0" || bad "second run: changed=$c" "$(grep -E '^(changed|TASK)' <<<"$out" | tail -20)"
pre=("$(b64 "$H/.pi/agent/models.json")" "$(b64 "$H/.pi/agent/settings.json")")
out="$(run -vvv)"
l="$(leaks "$out" "${pre[@]}" "$(b64 "$H/.pi/agent/models.json")" "$(b64 "$H/.pi/agent/settings.json")")"
[ -z "$l" ] && ok "a run that reads the files, at -vvv: nothing of them in the output" || bad "a reading run at -vvv printed" "$l"
# Make both writes happen: the router provider gone from models.json, another defaultModel in settings.json.
python3 -c '
import json, sys
m, s = (sys.argv[1] + "/.pi/agent/" + f for f in ("models.json", "settings.json"))
d = json.load(open(m)); del d["providers"][sys.argv[2]]; json.dump(d, open(m, "w"))
d = json.load(open(s)); d["defaultModel"] = "my-model"; json.dump(d, open(s, "w"))' "$H" "$PROVIDER"
pre=("$(b64 "$H/.pi/agent/models.json")" "$(b64 "$H/.pi/agent/settings.json")")
out="$(run -vvv)"
l="$(leaks "$out" "${pre[@]}" "$(b64 "$H/.pi/agent/models.json")" "$(b64 "$H/.pi/agent/settings.json")")"
c="$(changed "$out")"
if [ -z "$l" ] && [ "$c" = 2 ]; then ok "a run that rewrites both files (changed=2), at -vvv: nothing of them in the output"
else bad "a writing run at -vvv: changed=$c" "$l"; fi
for f in models settings; do
	python3 -c 'import json, sys; d = json.load(open(sys.argv[1])); json.dump(dict(reversed(list(d.items()))), open(sys.argv[1], "w"), indent=4)' \
		"$H/.pi/agent/$f.json"
done
cp "$H/.pi/agent/settings.json" "$T/settings.pi-order"
out="$(run)"; c="$(changed "$out")"
if [ "$c" = 0 ] && cmp -s "$H/.pi/agent/settings.json" "$T/settings.pi-order"; then
	ok "after Pi rewrote both files (other key order, other indent): changed=0, the files left as Pi wrote them"
else bad "after a rewrite in Pi's order: changed=$c"; fi

# ---- 4. the pins ---------------------------------------------------------------------------------------------------
python3 -c 'import json, sys; p = sys.argv[1]; d = json.load(open(p)); d["defaultModel"] = "my-model"; json.dump(d, open(p, "w"))' \
	"$H/.pi/agent/settings.json"
out="$(run)"
r="$(check pin 'problems += [] if s["defaultModel"] == model else ["defaultModel not pinned back: " + s["defaultModel"]]')"
[ "$r" = ok ] && [ "$(changed "$out")" = 1 ] && ok "a defaultModel the user changed is pinned back (changed=1)" || bad "pin back" "$r changed=$(changed "$out")"
out="$(run -e dev_worker_pi_thinking_level=ultra)"
r="$(check level 'problems += [] if s["defaultThinkingLevel"] == effort else ["thinking level changed to " + s["defaultThinkingLevel"]]')"
[ "$r" = ok ] && [ "$(changed "$out")" = 0 ] && ok "a thinking level Pi lacks (ultra) is left unmanaged" || bad "unknown level" "$r"

# ---- 5. --check ------------------------------------------------------------------------------------------------------
rm -f "$CMD" "$H2/.pi/agent/models.json"
out="$(run --check)"
if [ "$(failed "$out")" = 0 ] && [ ! -e "$CMD" ] && [ ! -e "$H2/.pi/agent/models.json" ] && [ "$(changed "$out")" -ge 2 ]; then
	ok "--check reports the missing command and file and writes neither"
else bad "--check" "$(tail -20 <<<"$out")"; fi
out="$(run)"; [ -x "$CMD" ] && [ -e "$H2/.pi/agent/models.json" ] || bad "restore after --check" "$(tail -20 <<<"$out")"

# ---- 6. a file that is not JSON ----------------------------------------------------------------------------------
cp "$H2/.pi/agent/settings.json" "$T/settings2.orig"
for broken in '{"theme": "'"$SECRET"'", broken' '["'"$SECRET"'"]' '{"providers": ["'"$SECRET"'"]}'; do
	printf '%s\n' "$broken" >"$H2/.pi/agent/settings.json"
	out="$(run -v)"
	l="$(leaks "$out" "$(b64 "$H2/.pi/agent/settings.json")")"
	if [ "$(failed "$out")" != 0 ] && [ -z "$l" ] && grep -qF "$H2/.pi/agent/settings.json" <<<"$out"; then
		ok "a settings.json that is not a JSON object (${broken:0:12}...) stops the run, named, its content not in the output"
	else bad "not a JSON object: ${broken:0:12}..." "failed=$(failed "$out") leaked=[$l]"; fi
done
cp "$T/settings2.orig" "$H2/.pi/agent/settings.json"

# ---- 7. a default model Pi would not list ----------------------------------------------------------------------------
out="$(run -e dev_worker_pi_default_model=not-listed)"
if [ "$(failed "$out")" != 0 ] && grep -qF "dev_worker_pi_default_model must be" <<<"$out"; then ok "a default model Pi does not list is refused"
else bad "unlisted default model" "$(tail -10 <<<"$out")"; fi

# ---- 8. off --------------------------------------------------------------------------------------------------------
for how in "dev_worker_pi_enabled=false" "dev_worker_codex_router_enabled=false"; do
	out="$(run)"   # back on first
	pre=("$(b64 "$H/.pi/agent/models.json")" "$(b64 "$H/.pi/agent/settings.json")")
	out="$(run -vvv -e "$how")"
	l="$(leaks "$out" "${pre[@]}" "$(b64 "$H/.pi/agent/models.json")" "$(b64 "$H/.pi/agent/settings.json")")"
	[ -z "$l" ] || bad "off ($how) at -vvv printed" "$l"
	r="$(check off '
if m["providers"].get(provider) or (m2 and m2["providers"].get(provider)):
    problems.append("the router provider is still there")
if not m["providers"].get("mine") or m["providers"]["mine"]["apiKey"] != secret:
    problems.append("the own provider went")
for name, ss in (("tester", s), ("tester2", s2)):
    if ss and ("defaultProvider" in ss or "defaultModel" in ss):
        problems.append(name + ": a default naming the router is still there")
if (s.get("theme"), s.get("quietStartup")) != ("dark", True):
    problems.append("own settings went")
')"
	if [ "$(failed "$out")" = 0 ] && [ ! -e "$CMD" ] && [ "$r" = ok ]; then
		ok "off ($how): the command, the provider and its defaults go; the user's own stay"
	else bad "off ($how)" "$r; command present=$([ -e "$CMD" ] && echo yes || echo no)"; fi
	out="$(run -e "$how")"; c="$(changed "$out")"
	[ "$c" = 0 ] && ok "off ($how), again: changed=0" || bad "off again: changed=$c"
done
# A user's own defaults are not the role's to remove.
python3 -c 'import json, sys; p = sys.argv[1]; d = json.load(open(p)); d.update(defaultProvider="mine", defaultModel="my-model"); json.dump(d, open(p, "w"))' \
	"$H/.pi/agent/settings.json"
out="$(run -e dev_worker_pi_enabled=false)"
r="$(check own-defaults 'problems += [] if (s.get("defaultProvider"), s.get("defaultModel")) == ("mine", "my-model") else ["own defaults removed"]')"
[ "$r" = ok ] && ok "off leaves defaults that name another provider" || bad "off: own defaults" "$r"

echo
if [ "$fails" -eq 0 ]; then echo "test-pi-command: all passed"; exit 0; fi
echo "test-pi-command: $fails FAILED"; exit 1
