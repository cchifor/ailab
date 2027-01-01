#!/usr/bin/env bash
# Test for tasks/pi.yml (`pi` on PATH and each user's Pi on the LLM router; owner, 2026-12-31).
#
# Converges the role's REAL pi.yml through ansible-playbook into temporary homes: a throwaway role holding that task file,
# then a marker task (a later part of the converge), then the role's REAL last task (the Pi files check from
# tasks/main.yml), with the role defaults and templates/pi-command.j2. `become`/`become_user` and owner/group are
# stripped (no root and no per-user accounts here; section 0 checks them statically, section 9 runs them for real). The
# runtime is fake: its bin/pi is the REAL files/qwen-pi-bin, its node prints its arguments. Checks:
#   0. statically: every task of pi.yml that touches a home runs as that user (become_user: item.name), none follows
#      a link or sets an owner there; tasks/main.yml and dev_operator's tasks/main.yml both end with the Pi files check;
#   1. the command runs the runtime's bin/pi with the caller's arguments, and resolves the release; a symlink to bin/pi
#      does not (why the command is a wrapper);
#   2. on: models.json gets the router provider (the codex model, the Responses API, the key COMMAND, no literal key)
#      beside the user's own provider, unchanged; settings.json gets the three defaults beside the user's own settings;
#      files 0600, directories 0700; a user with no ~/.pi gets both files;
#   3. the second run reports changed=0; so does a run after Pi rewrote both files in its own key order and indent;
#      nothing of a user's own files (a literal key in its provider, a value in its settings) reaches the output, as
#      text or as base64, at -vvv, in a run that only reads them, one that rewrites both and one that removes the
#      role's part (section 8);
#   4. a defaultModel the user changed is pinned back (as codex's `model`); a thinking level Pi lacks is left unmanaged;
#   5. --check changes nothing;
#   6. a file that is not a JSON object (not JSON, a list, `providers` not an object) is left as it is, the other
#      user's files still converge, the later task still runs, and the run fails at its end naming the file, without
#      its content in the output; with pi off, such a file is no failure; the same for a models.json or a ~/.pi that
#      is a link (neither it nor what it points to is touched);
#   7. a default model Pi would not list is refused;
#   8. off (pi off, or the router off): the command, the provider and the two defaults naming it go; the user's own
#      provider and settings stay; the next run reports changed=0;
#   9. ONLY with PI_TEST_AS_ROOT=1, as root in a THROWAWAY container (it creates users): the real pi.yml with its
#      `become` (su, pipelining as ansible.cfg), real users: a models.json linked to a root-owned JSON file, and a
#      ~/.pi linked to a root-owned directory, leave both untouched (content, owner, mode) and fail the run at its end
#      naming them; a plain user's files are created by that user. NOT RUN otherwise (CI has no root to spare).
#
# Linux only. Needs ansible-playbook and python3 with PyYAML (CI: the converge step's venv,
# .gitea/workflows/dev-worker-scripts.yaml); a missing one FAILS the suite, it never skips.
# Usage: bash ansible/roles/dev_worker/tests/test-pi-command.sh   (exit 0 = pass)
#   section 9 too: docker run --rm -e PI_TEST_AS_ROOT=1 -v "$PWD:/repo:ro" python:3.12 bash -c \
#     'pip install -q ansible==14.0.0 && bash /repo/ansible/roles/dev_worker/tests/test-pi-command.sh'
set -uo pipefail
ROLE="$(cd "$(dirname "$0")/.." && pwd)"
OPERATOR_MAIN="$ROLE/../dev_operator/tasks/main.yml"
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
default() { python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))[sys.argv[2]])' "$ROLE/defaults/main.yml" "$1"; }
MODEL="$(default dev_worker_codex_model)"
EFFORT="$(default dev_worker_codex_reasoning_effort)"
PROVIDER="$(default dev_worker_codex_router_provider)"

# ---- 0. statically: as the user, no link followed, both roles end with the check ---------------------------------
r="$(python3 - "$ROLE/tasks/pi.yml" "$ROLE/tasks/main.yml" "$OPERATOR_MAIN" <<'PY'
import json, sys, yaml
pi, worker_main, operator_main = sys.argv[1:]
problems = []
for t in yaml.safe_load(open(pi)):
    text = json.dumps(t)
    if "item.home" in text and (t.get("become") is not True or t.get("become_user") != "{{ item.name }}"):
        problems.append("touches a home, not as the user: " + t["name"])
    for v in t.values():
        if isinstance(v, dict):
            if "follow" in v:
                problems.append("follows links: " + t["name"])
            if "item" in str(v.get("owner", "")) + str(v.get("group", "")):
                problems.append("sets a user's owner as root: " + t["name"])
for f in (worker_main, operator_main):
    last = yaml.safe_load(open(f))[-1]
    if not ("ansible.builtin.fail" in last and last.get("tags") == ["pi"]
            and "dev_worker_pi_bad_files" in str(last.get("when"))):
        problems.append(f + ": its last task is not the Pi files check")
print("ok" if not problems else "; ".join(problems))
PY
)"
[ "$r" = ok ] && ok "pi.yml touches a home only as that user, follows no link, sets no owner there; both roles end with the check" \
	|| bad "static" "$r"

# ---- a fake runtime: the real bin/pi wrapper, a node that prints what it was asked to run ------------------------
R="$T/qwen-pi"
mkdir -p "$R/releases/r1/bin" "$R/releases/r1/node/bin" "$T/bin"
cp "$ROLE/files/qwen-pi-bin" "$R/releases/r1/bin/pi"
printf '%s\n' '#!/bin/sh' 'echo "node=$0"' 'echo "args=$*"' >"$R/releases/r1/node/bin/node"
chmod 755 "$R/releases/r1/bin/pi" "$R/releases/r1/node/bin/node"
ln -s "$R/releases/r1" "$R/current"

# ---- the throwaway role and play: pi.yml, a later task, the role's last task -------------------------------------
# make_role <dir> <strip become: yes|no> <marker file>
make_role() {
	mkdir -p "$1/dev_worker/tasks" "$1/dev_worker/defaults" "$1/dev_worker/templates"
	cp "$ROLE/defaults/main.yml" "$1/dev_worker/defaults/main.yml"
	cp "$ROLE/templates/pi-command.j2" "$1/dev_worker/templates/"
	python3 - "$ROLE/tasks/pi.yml" "$ROLE/tasks/main.yml" "$1/dev_worker/tasks/main.yml" "$2" "$3" <<'PY'
import sys, yaml
pi, worker_main, dest, strip, marker = sys.argv[1:]
tasks = yaml.safe_load(open(pi))
if strip == "yes":
    for t in tasks:
        t.pop("become", None)
        t.pop("become_user", None)
        for v in t.values():
            if isinstance(v, dict):
                v.pop("owner", None)
                v.pop("group", None)
tasks.append({"name": "A later part of the converge", "ansible.builtin.copy": {"content": "ran\n", "dest": marker}})
tasks.append(yaml.safe_load(open(worker_main))[-1])
yaml.safe_dump(tasks, open(dest, "w"), sort_keys=False)
PY
}
make_role "$T/roles" yes "$T/later-ran"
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
b64() { base64 -w0 <"$1"; }
# leaks <output> <base64 of a file>...: what of a user's file reached the output (nothing = nothing leaked)
leaks() {
	local o="$1" b; shift
	grep -qF "$SECRET" <<<"$o" && echo "the key as text"
	for b in "$@"; do [ -n "$b" ] && grep -qF "$b" <<<"$o" && echo "a file as base64 (${b:0:16}...)"; done
}
# check <what> <python body using m (models.json), s (settings.json) of $H, m2/s2 of $H2>: prints ok or the problem
check() {
	python3 - "$H" "$H2" "$MODEL" "$EFFORT" "$PROVIDER" "$SECRET" <<PY
import json, os, sys
h, h2, model, effort, provider, secret = sys.argv[1:]
def load(p):   # None: absent, or not JSON (section 6 breaks a file on purpose)
    try:
        return json.load(open(p))
    except (OSError, ValueError):
        return None
m, s = load(h + "/.pi/agent/models.json"), load(h + "/.pi/agent/settings.json")
m2, s2 = load(h2 + "/.pi/agent/models.json"), load(h2 + "/.pi/agent/settings.json")
problems = []
$2
print("ok" if not problems else "; ".join(problems))
PY
}
ON_CHECK='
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
if s and (s.get("theme"), s.get("quietStartup"), s.get("note")) != ("dark", True, secret):
    problems.append("tester: own settings changed")
'

# ---- fixtures: tester's own provider (a literal key, as Pi allows) and own settings -----------------------------
mkdir -p "$H/.pi/agent" "$H2"
cat >"$H/.pi/agent/models.json" <<EOF
{"providers": {"mine": {"baseUrl": "https://example.invalid/v1", "api": "openai-completions", "apiKey": "$SECRET",
 "models": [{"id": "my-model"}]}}}
EOF
cat >"$H/.pi/agent/settings.json" <<EOF
{"theme": "dark", "defaultProvider": "mine", "defaultModel": "my-model", "quietStartup": true, "note": "$SECRET"}
EOF
chmod 755 "$H/.pi" "$H/.pi/agent"
chmod 644 "$H/.pi/agent/models.json" "$H/.pi/agent/settings.json"

# ---- 1. the command ---------------------------------------------------------------------------------------------
out="$(run)"
if [ "$(failed "$out")" = 0 ] && [ -x "$CMD" ] && [ -e "$T/later-ran" ]; then ok "on: the converge passes and writes the command"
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
r="$(check provider "$ON_CHECK")"
[ "$r" = ok ] && ok "on: the router provider and the pinned defaults; the user's own provider and settings unchanged" \
	|| bad "on: provider/defaults" "$r"
modes="$(mode "$H/.pi") $(mode "$H/.pi/agent") $(mode "$H/.pi/agent/models.json") $(mode "$H/.pi/agent/settings.json") $(mode "$H2/.pi") $(mode "$H2/.pi/agent") $(mode "$H2/.pi/agent/models.json")"
[ "$modes" = "700 700 600 600 700 700 600" ] && ok "modes: directories 0700, files 0600 (made so, or created so)" || bad "modes" "$modes"

# ---- 3. idempotence, rewrites in Pi's order, and nothing of the files in the output -------------------------------
out="$(run)"
c="$(changed "$out")"; [ "$c" = 0 ] && ok "second run: changed=0" || bad "second run: changed=$c" "$(grep -E '^(changed|TASK)' <<<"$out" | tail -20)"
pre=("$(b64 "$H/.pi/agent/models.json")" "$(b64 "$H/.pi/agent/settings.json")")
out="$(run -vvv)"
l="$(leaks "$out" "${pre[@]}")"
[ -z "$l" ] && ok "a run that reads the files, at -vvv: nothing of them in the output" || bad "a reading run at -vvv printed" "$l"
python3 -c '
import json, sys
m, s = (sys.argv[1] + "/.pi/agent/" + f for f in ("models.json", "settings.json"))
d = json.load(open(m)); del d["providers"][sys.argv[2]]; json.dump(d, open(m, "w"))
d = json.load(open(s)); d["defaultModel"] = "my-model"; json.dump(d, open(s, "w"))' "$H" "$PROVIDER"
pre=("$(b64 "$H/.pi/agent/models.json")" "$(b64 "$H/.pi/agent/settings.json")")
out="$(run -vvv)"
l="$(leaks "$out" "${pre[@]}" "$(b64 "$H/.pi/agent/models.json")" "$(b64 "$H/.pi/agent/settings.json")")"
r="$(check rewrite "$ON_CHECK")"
if [ -z "$l" ] && [ "$r" = ok ] && [ "$(changed "$out")" = 1 ]; then
	ok "a run that rewrites both files, at -vvv: both back, nothing of them in the output"
else bad "a writing run at -vvv: changed=$(changed "$out") check=$r" "$l"; fi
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

# ---- 6. a file that is not a JSON object ---------------------------------------------------------------------------
cp "$H2/.pi/agent/settings.json" "$T/settings2.orig"
for broken in '{"theme": "'"$SECRET"'", broken' '["'"$SECRET"'"]' '{"providers": ["'"$SECRET"'"]}'; do
	f="$H2/.pi/agent/settings.json"
	[ "${broken:0:13}" = '{"providers":' ] && f="$H2/.pi/agent/models.json"
	cp "$f" "$T/broken.orig"
	printf '%s\n' "$broken" >"$f"
	cp "$f" "$T/broken.mine"
	python3 -c 'import json, sys; p = sys.argv[1]; d = json.load(open(p)); d["defaultModel"] = "my-model"; json.dump(d, open(p, "w"))' \
		"$H/.pi/agent/settings.json"   # tester's file drifts in the same run
	rm -f "$T/later-ran"
	out="$(run -v)"
	l="$(leaks "$out" "$(b64 "$f")")"
	r="$(check other 'problems += [] if s["defaultModel"] == model else ["tester not converged"]')"
	if [ "$(failed "$out")" = 1 ] && grep -q 'Every user.s Pi files converged' <<<"$out" && grep -qF "$f" <<<"$out" \
		&& [ -z "$l" ] && cmp -s "$f" "$T/broken.mine" && [ -e "$T/later-ran" ] && [ "$r" = ok ]; then
		ok "$(basename "$f") not a JSON object (${broken:0:12}...): left as it is, the other user converged, the later task ran, the run failed at its end naming it, no content in the output"
	else bad "not a JSON object: ${broken:0:12}..." "failed=$(failed "$out") leaked=[$l] later=$([ -e "$T/later-ran" ] && echo yes || echo no) other=$r $(grep -E 'FAILED|fatal' <<<"$out" | head -3)"; fi
	out="$(run -e dev_worker_pi_enabled=false)"
	[ "$(failed "$out")" = 0 ] && cmp -s "$f" "$T/broken.mine" && ok "  ...and with pi off it is no failure, and left as it is" \
		|| bad "pi off with a broken file" "failed=$(failed "$out")"
	cp "$T/broken.orig" "$f"
	out="$(run)"
done
# A link among the Pi paths is named and left as it is, wherever it points (here: a place the user may write).
printf '%s\n' '{"elsewhere": true}' >"$T/elsewhere.json"
cp "$T/elsewhere.json" "$T/elsewhere.orig"
mv "$H2/.pi/agent/models.json" "$T/models2.orig"
ln -s "$T/elsewhere.json" "$H2/.pi/agent/models.json"
rm -f "$T/later-ran"
out="$(run)"
if [ "$(failed "$out")" = 1 ] && grep -qF "$H2/.pi/agent/models.json: a link" <<<"$out" && [ -L "$H2/.pi/agent/models.json" ] \
	&& cmp -s "$T/elsewhere.json" "$T/elsewhere.orig" && [ -e "$T/later-ran" ]; then
	ok "a models.json that is a link: left as it is (its target too), the later task ran, the run failed at its end naming it"
else bad "a linked models.json" "failed=$(failed "$out") $(grep -E 'Pi files left' <<<"$out" | head -2)"; fi
rm "$H2/.pi/agent/models.json"
mv "$T/models2.orig" "$H2/.pi/agent/models.json"
mv "$H2/.pi" "$T/pi2.real"
ln -s "$T/pi2.real" "$H2/.pi"
before="$(cd "$T/pi2.real" && find . -exec stat -c '%n %a' {} + | sort | md5sum) $(cat "$T/pi2.real/agent/"*.json | md5sum)"
out="$(run)"
after="$(cd "$T/pi2.real" && find . -exec stat -c '%n %a' {} + | sort | md5sum) $(cat "$T/pi2.real/agent/"*.json | md5sum)"
if [ "$(failed "$out")" = 1 ] && grep -qF "$H2/.pi: a link" <<<"$out" && [ -L "$H2/.pi" ] && [ "$before" = "$after" ]; then
	ok "a ~/.pi that is a link: left as it is (nothing under its target touched), the run failed at its end naming it"
else bad "a linked ~/.pi" "failed=$(failed "$out") same=$([ "$before" = "$after" ] && echo yes || echo no)"; fi
out="$(run -e dev_worker_pi_enabled=false)"
[ "$(failed "$out")" = 0 ] && [ -L "$H2/.pi" ] && ok "  ...and with pi off it is no failure, and left as it is" || bad "pi off with a linked ~/.pi"
rm "$H2/.pi"
mv "$T/pi2.real" "$H2/.pi"
out="$(run)"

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
	r="$(check off '
if m["providers"].get(provider) or (m2 and m2["providers"].get(provider)):
    problems.append("the router provider is still there")
if not m["providers"].get("mine") or m["providers"]["mine"]["apiKey"] != secret:
    problems.append("the own provider went")
for name, ss in (("tester", s), ("tester2", s2)):
    if ss and ("defaultProvider" in ss or "defaultModel" in ss):
        problems.append(name + ": a default naming the router is still there")
if (s.get("theme"), s.get("quietStartup"), s.get("note")) != ("dark", True, secret):
    problems.append("own settings went")
')"
	if [ "$(failed "$out")" = 0 ] && [ ! -e "$CMD" ] && [ "$r" = ok ] && [ -z "$l" ]; then
		ok "off ($how), at -vvv: the command, the provider and its defaults go; the user's own stay; nothing of them in the output"
	else bad "off ($how)" "$r; leaked=[$l]; command present=$([ -e "$CMD" ] && echo yes || echo no)"; fi
	out="$(run -e "$how")"; c="$(changed "$out")"
	[ "$c" = 0 ] && ok "off ($how), again: changed=0" || bad "off again: changed=$c"
done
# A user's own defaults are not the role's to remove.
python3 -c 'import json, sys; p = sys.argv[1]; d = json.load(open(p)); d.update(defaultProvider="mine", defaultModel="my-model"); json.dump(d, open(p, "w"))' \
	"$H/.pi/agent/settings.json"
out="$(run -e dev_worker_pi_enabled=false)"
r="$(check own-defaults 'problems += [] if (s.get("defaultProvider"), s.get("defaultModel")) == ("mine", "my-model") else ["own defaults removed"]')"
[ "$r" = ok ] && ok "off leaves defaults that name another provider" || bad "off: own defaults" "$r"

# ---- 9. as root, real users, real become: what a user links to stays root's ---------------------------------------
echo "[9] real users and become (PI_TEST_AS_ROOT=1, root, in a throwaway container)"
if [ "${PI_TEST_AS_ROOT:-}" != 1 ]; then
	echo "  NOT RUN: PI_TEST_AS_ROOT is not 1 (see the header)"
elif [ "$(id -u)" != 0 ] || ! command -v useradd >/dev/null || ! command -v su >/dev/null; then
	bad "PI_TEST_AS_ROOT=1 needs root, useradd and su"
else
	chmod 755 "$T"
	U="$T/users"; mkdir -m 755 "$U"
	mkdir -m 755 "$T/rootowned" "$T/rootdir"
	printf '%s\n' '{"a": 1}' >"$T/rootowned/daemon.json"; chmod 644 "$T/rootowned/daemon.json"
	sum_before="$(sha256sum <"$T/rootowned/daemon.json")"
	for u in pilink1 pilink2 piplain; do   # a fresh home each run, also for a user an earlier run made
		{ id "$u" >/dev/null 2>&1 || useradd -M -s /bin/bash "$u"; } && usermod -d "$U/$u" "$u" \
			&& install -d -o "$u" -g "$u" -m 755 "$U/$u" || bad "cannot make the user $u"
	done
	su pilink1 -c "mkdir -p ~/.pi/agent && ln -s '$T/rootowned/daemon.json' ~/.pi/agent/models.json"
	su pilink2 -c "ln -s '$T/rootdir' ~/.pi"
	# Its own directory: Ansible looks for roles beside the playbook first, and $T/roles is the stripped copy.
	mkdir -p "$T/as-root"
	make_role "$T/as-root/roles" no "$T/later-ran-root"
	cat >"$T/as-root/play.yml" <<EOF
- hosts: localhost
  connection: local
  gather_facts: false
  vars:
    ansible_become_method: su
    dev_worker_users: [{name: pilink1, home: "$U/pilink1"}, {name: pilink2, home: "$U/pilink2"}, {name: piplain, home: "$U/piplain"}]
    dev_worker_pi_command: "$T/bin/pi-root"
    dev_worker_qwen_pi_root: "$R"
    dev_worker_codex_router_enabled: true
  roles: [dev_worker]
EOF
	out="$(ANSIBLE_ROLES_PATH="$T/as-root/roles" ANSIBLE_PIPELINING=1 ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=0 \
		ANSIBLE_INVENTORY_UNPARSED_WARNING=0 ansible-playbook -i localhost, "$T/as-root/play.yml" 2>&1)"
	st_file="$(stat -c '%U %a' "$T/rootowned/daemon.json") $(sha256sum <"$T/rootowned/daemon.json")"
	st_dir="$(stat -c '%U %a' "$T/rootdir") $(ls -A "$T/rootdir" | wc -l)"
	if [ "$st_file" = "root 644 $sum_before" ] && [ "$st_dir" = "root 755 0" ]; then
		ok "a models.json linked to a root-owned file, and a ~/.pi linked to a root-owned directory: both untouched"
	else bad "root-owned targets changed" "file: $st_file / dir: $st_dir"; fi
	if [ "$(failed "$out")" = 1 ] && grep -qF "$U/pilink1/.pi/agent/models.json" <<<"$out" && grep -qF "$U/pilink2/.pi" <<<"$out" \
		&& [ -e "$T/later-ran-root" ]; then
		ok "the run went on and failed at its end, naming both users' files"
	else bad "root run: failed=$(failed "$out")" "$(grep -E 'fatal|FAILED|Pi files left' <<<"$out" | head -5)"; fi
	owners="$(stat -c '%U %a' "$U/piplain/.pi" "$U/piplain/.pi/agent" "$U/piplain/.pi/agent/models.json" "$U/piplain/.pi/agent/settings.json" 2>&1 | tr '\n' ' ')"
	[ "$owners" = "piplain 700 piplain 700 piplain 600 piplain 600 " ] && ok "a plain user's directories and files are made by that user (0700, 0600)" \
		|| bad "plain user's files" "$owners"
fi

echo
if [ "$fails" -eq 0 ]; then echo "test-pi-command: all passed"; exit 0; fi
echo "test-pi-command: $fails FAILED"; exit 1
