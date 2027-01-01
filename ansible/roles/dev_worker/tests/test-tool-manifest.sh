#!/usr/bin/env bash
# The tool manifest (files/tool-manifest.json) under the REAL ansible-core, and dev_worker_docker_address_pools.
#
# WHY: defaults/main.yml reads every pinned version, checksum, npm package and three apt lists from the manifest
# through a lookup. A lookup that does not resolve where a variable is used (the role's own tasks, or the
# openbao_agent role that openbao.yml imports and hands dev_worker_openbao_version) would leave a template string
# where a version belongs, and a daily converge would carry it to every worker. Plain jinja2 cannot show this:
# only Ansible resolves the lookup's search path (ansible-macro-output-differs-from-jinja2 is the same family).
# And daemon.json with no address pools (the default) must stay the file the live workers have, byte for byte.
#
# [A] render-role.py renders the whole role (defaults alone; the fleet's group_vars with dev-worker-3 and -4;
#     an override fixture): every manifest-derived variable resolves to the manifest's value with the same type,
#     unless the inventory sets it, when the inventory's value wins (host_vars/group_vars overrides stay
#     supported), and the tasks using them render: yq's URL, bao's URL and checksum inside openbao_agent, the
#     three apt lists.
# [B] daemon.json: with no pools, exactly the template minus its pools block (= the file before this variable
#     existed); with pools, valid JSON that differs only by default-address-pools.
# [C] the pools check in tasks/docker.yml through ansible-playbook: dockerd's shape is accepted; a range that
#     overlaps the LAN (192.168.0.0/23) or the Lab VLAN (192.168.3.0/24) and malformed entries are refused.
# [D] BASE_ROLES=<roles dir of a base tree>: the role rendered from both trees must not differ, except for added
#     variables and added tasks that render nothing (an empty loop). NOT RUN without BASE_ROLES: CI has no base
#     tree. Run it for a change that must not alter what the live workers get:
#       mkdir /tmp/base && git archive origin/main ansible/roles/dev_worker ansible/roles/openbao_agent | tar -x -C /tmp/base
#       BASE_ROLES=/tmp/base/ansible/roles bash ansible/roles/dev_worker/tests/test-tool-manifest.sh
#
# Linux only. Needs ansible-playbook (CI: ansible==14.0.0 in the converge venv,
# .gitea/workflows/dev-worker-scripts.yaml) and python3 with PyYAML; a missing one FAILS the suite, it never skips.
#
# Usage: bash ansible/roles/dev_worker/tests/test-tool-manifest.sh   (exit 0 = pass)
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROLE="$(cd "$HERE/.." && pwd)"
ROLES="$(cd "$ROLE/.." && pwd)"
ANSIBLE_DIR="$(cd "$ROLES/.." && pwd)"
command -v ansible-playbook >/dev/null 2>&1 || { echo "FATAL: ansible-playbook not found"; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "FATAL: python3 not found"; exit 2; }
python3 -c 'import yaml, ansible' 2>/dev/null || { echo "FATAL: python3 lacks PyYAML or ansible"; exit 2; }
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
fails=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; fails=$((fails + 1)); [ -z "${2:-}" ] || printf '    %s\n' "$2"; }
render() { python3 "$HERE/render-role.py" "$@" >/dev/null; }

FLEET="$ANSIBLE_DIR/group_vars/dev_workers.yml"
# The fleet's variables for a host, as render-role.py arguments: group_vars, and the host's host_vars file
# when it has one (the herdr rollback deletes host_vars/dev-worker-4.yml; that must not break this suite).
fleet_args() { # HOST NAME_OF_ARRAY
	local -n out="$2"
	out=(--host "$1" "$FLEET")
	if [ -f "$ANSIBLE_DIR/host_vars/$1.yml" ]; then
		out+=("$ANSIBLE_DIR/host_vars/$1.yml")
	else
		echo "  note: no host_vars/$1.yml; $1 renders with group_vars/dev_workers.yml alone"
	fi
}
fleet_args dev-worker-3 FLEET3
fleet_args dev-worker-4 FLEET4
printf '%s\n' 'dev_worker_docker_address_pools:' '  - {base: 10.251.0.0/16, size: 24}' '  - {base: 10.252.0.0/16, size: 26}' \
	>"$T/pools.yml"
printf '%s\n' 'dev_worker_docker_address_pools:' >"$T/pools-null.yml"
# An inventory override of manifest-derived variables (the defaults promise host_vars/-e still win): a pin, the
# bao pin and checksum handed to openbao_agent, and an apt list.
printf '%s\n' 'dev_worker_yq_version: "4.45.0"' 'dev_worker_openbao_version: "2.5.6"' \
	'dev_worker_openbao_sha256: "0000000000000000000000000000000000000000000000000000000000000abc"' \
	'dev_worker_base_packages: [jq, git]' >"$T/override.yml"
render "$ROLES" "$T/defaults.json" || { echo "FATAL: render-role.py failed on the role's defaults"; exit 1; }
render "$ROLES" "$T/override.json" "$T/override.yml" || { echo "FATAL: render-role.py failed with an override"; exit 1; }
render "$ROLES" "$T/fleet3.json" "${FLEET3[@]}" || { echo "FATAL: render-role.py failed with the fleet's variables (dev-worker-3)"; exit 1; }
render "$ROLES" "$T/fleet4.json" "${FLEET4[@]}" || { echo "FATAL: render-role.py failed with the fleet's variables (dev-worker-4)"; exit 1; }
render "$ROLES" "$T/pools.json" "$T/pools.yml" || { echo "FATAL: render-role.py failed with address pools set"; exit 1; }
render "$ROLES" "$T/pools-null.json" "$T/pools-null.yml" || { echo "FATAL: render-role.py failed with a null address pools"; exit 1; }

# ---- [A] the manifest-derived variables and the tasks that use them, under real Ansible ------------------------
echo "[A] manifest-derived defaults resolve under ansible-core"
join() { local IFS=:; printf '%s' "$*"; }
# Each render and the variable files it was given (their values win over the manifest, as in a converge).
out="$(python3 - "$ROLE" "$T" "defaults=" "fleet3=$(join "${FLEET3[@]:2}")" "fleet4=$(join "${FLEET4[@]:2}")" \
	"override=$T/override.yml" <<'PY'
import json, re, sys
import yaml
role, t = sys.argv[1:3]
sets = dict(a.split("=", 1) for a in sys.argv[3:])
manifest = json.load(open(role + "/files/tool-manifest.json"))
tools = manifest["tools"]
defaults = yaml.safe_load(open(role + "/defaults/main.yml"))
problems = []

def expected(expr):
    """The manifest value a default's `{{ dev_worker_tools... }}` expression names (the forms defaults/main.yml uses)."""
    m = re.fullmatch(r"\{\{ dev_worker_tools(?:\.([a-z0-9_]+)|\['([a-z0-9-]+)'\])\.([a-z0-9_]+)(\[0\])? \}\}", expr)
    if m:
        v = tools[m.group(1) or m.group(2)][m.group(3)]
        return v[0] if m.group(4) else v
    m = re.search(r"selectattr\('value.task_file', 'eq', '([a-z_]+\.yml)'\) \| selectattr\('value.install', 'eq', 'apt'\)", expr)
    if m:
        return [p for x in tools.values() if x["task_file"] == m.group(1) and x["install"] == "apt" for p in x["packages"]]
    if expr.startswith("{{ lookup('ansible.builtin.file', 'tool-manifest.json')"):
        return manifest
    if expr == "{{ dev_worker_tool_manifest.tools }}":
        return tools
    raise KeyError(expr)

derived = {k: v for k, v in defaults.items() if isinstance(v, str) and re.search(r"dev_worker_(tools|tool_manifest)\b|tool-manifest", v)}
if len(derived) < 20:
    problems.append("only %d manifest-derived defaults found" % len(derived))
overridden = 0
for name, files in sets.items():
    given = {}
    for f in filter(None, files.split(":")):
        given.update(yaml.safe_load(open(f)) or {})
    if {"dev_worker_tools", "dev_worker_tool_manifest"} & set(given):
        problems.append("%s: overrides the manifest itself; this check cannot tell what to expect" % name)
        continue
    effective = {}
    for k, expr in derived.items():
        if k in given:
            effective[k] = given[k]  # the inventory's value wins over the lookup, as the defaults promise
            overridden += 1
        else:
            try:
                effective[k] = expected(expr)
            except KeyError:
                problems.append("%s: cannot work out what %s should be: %s" % (name, k, expr))
    dump = json.load(open("%s/%s.json" % (t, name)))
    for k, want in effective.items():
        got = dump["variables"].get(k, {})
        if isinstance(want, str) and "{{" in want:
            continue  # an override that is itself a template: Ansible's business
        if "ok" not in got:
            problems.append("%s: %s did not render under ansible" % (name, k))
        elif got["ok"] != want or type(got["ok"]) is not type(want):
            problems.append("%s: %s rendered %r, expected %r" % (name, k, got["ok"], want))
    tasks = {x["key"]: x for x in dump["tasks"]}
    def args(key):
        x = tasks.get(key)
        a = x["items"][0]["args"] if x and x["items"] else {}
        return a.get("ok")
    v = effective.get
    a = args("openbao_agent/main.yml:Fetch the pinned bao release tarball")
    if not a or a.get("url") != tools["bao"]["url"].replace("{version}", v("dev_worker_openbao_version")) \
            or a.get("checksum") != "sha256:" + v("dev_worker_openbao_sha256"):
        problems.append("%s: openbao_agent's bao download is not the expected URL and checksum: %r" % (name, a))
    a = args("dev_worker/packages.yml:Install yq {{ dev_worker_yq_version }}")
    if not a or a.get("url") != tools["yq"]["url"].replace("{version}", v("dev_worker_yq_version")):
        problems.append("%s: yq's download is not the expected URL: %r" % (name, a))
    for key, var in (("dev_worker/packages.yml:Install base packages", "dev_worker_base_packages"),
                     ("dev_worker/toolchains.yml:Install Python + Go toolchains", "dev_worker_toolchain_packages"),
                     ("dev_worker/docker.yml:Install Docker engine + CLI + Buildx + Compose", "dev_worker_docker_packages")):
        a = args(key)
        if not a or a.get("name") != v(var):
            problems.append("%s: %s did not install the expected list: %r" % (name, key, a))
# The override fixture must have exercised the precedence, not matched the manifest by accident.
fixture = yaml.safe_load(open(sets["override"]))
for k, val in fixture.items():
    if expected(derived[k]) == val:
        problems.append("override: %s equals the manifest's value, so it proves nothing" % k)
print("ok %d %d %d" % (len(derived), len(sets), overridden) if not problems else "\n".join(problems))
PY
)"
case "$out" in
ok\ *)
	set -- ${out#ok }
	ok "$1 manifest-derived defaults render as expected in $2 variable sets ($3 inventory overrides win over the manifest); bao, yq and the apt lists render from them"
	;;
*) bad "manifest-derived defaults" "$out" ;;
esac

# The same through a real ansible-playbook run: a copy of the role (its defaults, vars and manifest) whose tasks
# write what the role's own task context and the openbao_agent role (imported exactly as openbao.yml does, with a
# stub that records the variables it is handed) see.
mkdir -p "$T/roles/dev_worker/files" "$T/roles/dev_worker/tasks" "$T/roles/openbao_agent/tasks"
cp -r "$ROLE/defaults" "$ROLE/vars" "$T/roles/dev_worker/"
cp "$ROLE/files/tool-manifest.json" "$T/roles/dev_worker/files/"
python3 - "$ROLE" "$T" <<'PY' || { echo "FATAL: could not build the converge copy"; exit 2; }
import sys
import yaml
role, t = sys.argv[1:]
imp = [x for x in yaml.safe_load(open(role + "/tasks/openbao.yml")) if "ansible.builtin.import_role" in x]
assert len(imp) == 1 and imp[0]["ansible.builtin.import_role"]["name"] == "openbao_agent", imp
own = {"name": "What the role's own tasks see", "ansible.builtin.copy": {"dest": t + "/role.json", "content":
       "{{ {'yq': dev_worker_yq_version, 'node': dev_worker_node_major, 'codex': dev_worker_codex_version,"
       " 'claude_pkg': dev_worker_claude_code_pkg, 'base': dev_worker_base_packages} | to_json }}"}}
yaml.safe_dump([own] + imp, open(t + "/roles/dev_worker/tasks/main.yml", "w"), sort_keys=False)
stub = {"name": "What openbao_agent is handed", "ansible.builtin.copy": {"dest": t + "/bao.json", "content":
        "{{ {'version': openbao_agent_version, 'sha256': openbao_agent_sha256} | to_json }}"}}
yaml.safe_dump([stub], open(t + "/roles/openbao_agent/tasks/main.yml", "w"))
play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
         "vars": {"dev_worker_users": [{"name": "tester", "home": t}]}, "roles": ["dev_worker"]}]
yaml.safe_dump(play, open(t + "/converge.yml", "w"))
PY
conv="$(ANSIBLE_ROLES_PATH="$T/roles" ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=0 ANSIBLE_INVENTORY_UNPARSED_WARNING=0 \
	ansible-playbook -i localhost, "$T/converge.yml" 2>&1)"
rc=$?
out="$(python3 - "$ROLE" "$T" <<'PY'
import json, sys
role, t = sys.argv[1:]
tools = json.load(open(role + "/files/tool-manifest.json"))["tools"]
try:
    own, bao = json.load(open(t + "/role.json")), json.load(open(t + "/bao.json"))
except (OSError, ValueError) as e:
    print("no result files: %s" % e)
    sys.exit()
want_own = {"yq": tools["yq"]["version"], "node": tools["nodejs"]["version"], "codex": tools["codex"]["version"],
            "claude_pkg": tools["claude-code"]["packages"][0],
            "base": [p for x in tools.values() if x["task_file"] == "packages.yml" and x["install"] == "apt" for p in x["packages"]]}
want_bao = {"version": tools["bao"]["version"], "sha256": tools["bao"]["sha256"]}
problems = []
if own != want_own:
    problems.append("the role's tasks saw %r" % own)
if bao != want_bao:
    problems.append("openbao_agent was handed %r" % bao)
print("ok" if not problems else "\n".join(problems))
PY
)"
if [ "$rc" -eq 0 ] && [ "$out" = ok ]; then
	ok "an ansible-playbook run resolves them in the role's tasks and in the imported openbao_agent role"
else
	bad "ansible-playbook run (rc=$rc)" "$out
$(tail -15 <<<"$conv")"
fi

# ---- [B] daemon.json with and without address pools ---------------------------------------------------------------
echo "[B] daemon.json"
out="$(python3 - "$ROLE" "$T" <<'PY'
import json, re, sys
import yaml
role, t = sys.argv[1:]
key = "dev_worker/docker.yml:Lay down /etc/docker/daemon.json (data-root, log rotation, live-restore, BuildKit GC)"
def rendered(name):
    x = {e["key"]: e for e in json.load(open("%s/%s.json" % (t, name)))["tasks"]}[key]
    return x["items"][0]["template"]["ok"]
problems = []
text = open(role + "/templates/daemon.json.j2").read()
block = re.compile(r"(?ms)^\{% if dev_worker_docker_address_pools \| default\(\[\], true\) \| length > 0 %\}\n.*?^\{% endif %\}\n")
if len(block.findall(text)) != 1:
    problems.append("the template has no single `{% if dev_worker_docker_address_pools | default([], true) | length > 0 %}` block")
before = block.sub("", text)
defaults = yaml.safe_load(open(role + "/defaults/main.yml"))
for var in ("dev_worker_buildkit_gc_reserved", "dev_worker_buildkit_gc_max_used", "dev_worker_buildkit_gc_min_free"):
    before = before.replace("{{ %s }}" % var, defaults[var])
if "{{" in before or "{%" in before:
    problems.append("the template outside the pools block has other expressions; extend this check")
for name in ("defaults", "fleet3", "fleet4", "pools-null"):
    if rendered(name) != before:
        problems.append("%s: daemon.json is not byte-identical to the template without the pools block" % name)
base = json.loads(rendered("defaults"))
with_pools = json.loads(rendered("pools"))
want = [{"base": "10.251.0.0/16", "size": 24}, {"base": "10.252.0.0/16", "size": 26}]
if with_pools.get("default-address-pools") != want:
    problems.append("with pools: default-address-pools is %r" % with_pools.get("default-address-pools"))
with_pools.pop("default-address-pools", None)
if with_pools != base:
    problems.append("with pools: the rest of daemon.json changed")
if "default-address-pools" in base:
    problems.append("without pools: the key is written")
print("ok" if not problems else "\n".join(problems))
PY
)"
if [ "$out" = ok ]; then
	ok "no pools ([] or a bare key): byte-identical to the template without its pools block; pools: valid JSON, only default-address-pools added"
else
	bad "daemon.json" "$out"
fi

# ---- [C] the pools check, through ansible-playbook -------------------------------------------------------------------
echo "[C] the dev_worker_docker_address_pools check (tasks/docker.yml)"
python3 - "$ROLE" "$T" <<'PY' || { echo "FATAL: could not extract the pools check"; exit 2; }
import sys
import yaml
role, t = sys.argv[1:]
name = "Check dev_worker_docker_address_pools (dockerd's shape, never the LAN)"
task = [x for x in yaml.safe_load(open(role + "/tasks/docker.yml")) if x.get("name") == name]
assert len(task) == 1, "expected one task named %r" % name
consts = yaml.safe_load(open(role + "/vars/main.yml"))
play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
         "vars": {"dev_worker_docker_pool_forbidden_cidrs": consts["dev_worker_docker_pool_forbidden_cidrs"]},
         "tasks": task}]
yaml.safe_dump(play, open(t + "/check.yml", "w"))
PY
check_pools() { # EXPECT(pass|fail) JSON DESCRIPTION
	local o rc
	o="$(ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=0 ANSIBLE_INVENTORY_UNPARSED_WARNING=0 \
		ansible-playbook -i localhost, "$T/check.yml" -e "{\"dev_worker_docker_address_pools\": $2}" 2>&1)"
	rc=$?
	if { [ "$1" = pass ] && [ "$rc" -eq 0 ]; } || { [ "$1" = fail ] && [ "$rc" -ne 0 ] && grep -q 'the LAN' <<<"$o"; }; then
		ok "$3"
	else
		bad "$3 (expected $1, rc=$rc)" "$(tail -5 <<<"$o")"
	fi
}
check_pools pass '[]' "no pools: nothing to check"
check_pools pass 'null' "a bare key (YAML null) is no pools, as [] is"
check_pools pass '[{"base": "10.251.0.0/16", "size": 24}]' "the fleet guest's 10.251.0.0/16 in /24s is accepted"
check_pools pass '[{"base": "192.168.4.0/24", "size": 26}, {"base": "172.30.0.0/16", "size": 24}]' "ranges next to the LAN and the VLANs are accepted"
check_pools fail '[{"base": "192.168.2.0/24", "size": 26}]' "the Infra VLAN (the operator VM's network since C2) is refused"
check_pools fail '[{"base": "192.168.2.128/26", "size": 28}]' "a range inside the Infra VLAN is refused"
check_pools fail '[{"base": "192.168.0.0/16", "size": 20}]' "dockerd's own 192.168.0.0/16 pool (it holds the LAN) is refused"
check_pools fail '[{"base": "192.168.1.128/25", "size": 28}]' "a range inside the LAN's second /24 is refused"
check_pools fail '[{"base": "192.168.3.0/24", "size": 26}]' "the Lab VLAN (the worker's own network since C1) is refused"
check_pools fail '[{"base": "192.168.3.192/26", "size": 28}]' "a range inside the Lab VLAN is refused"
check_pools fail '[{"base": "192.168.2.0/23", "size": 24}]' "a range that holds the Lab VLAN is refused"
check_pools fail '[{"base": "10.251.0.0/16", "size": 24}, {"base": "0.0.0.0/0", "size": 24}]' "a pool covering everything is refused, after a good one"
check_pools fail '["10.251.0.0/16"]' "a bare CIDR string (not dockerd's {base, size}) is refused"
check_pools fail '"10.251.0.0/16"' "a CIDR string instead of a list is refused with the check's message"
check_pools fail '{"base": "192.168.0.0/16", "size": 24}' "a single mapping instead of a list is checked as one entry"
check_pools fail '[{"base": "10.251.0.0/16"}]' "an entry without size is refused"
check_pools fail '[{"base": "10.251.0.0/16", "size": 8}]' "a size shorter than the base's prefix is refused"
check_pools fail '[{"base": "10.251.0.0/33", "size": 33}]' "a prefix over 32 is refused"
check_pools fail '[{"base": "10.251.300.0/16", "size": 24}]' "an octet over 255 is refused"

# ---- [D] against a base tree ---------------------------------------------------------------------------------------
echo "[D] the role rendered from BASE_ROLES and from this tree"
if [ -z "${BASE_ROLES:-}" ]; then
	echo "  NOT RUN: BASE_ROLES is not set (see the header)"
else
	[ -d "$BASE_ROLES/dev_worker" ] || { echo "FATAL: BASE_ROLES=$BASE_ROLES has no dev_worker role"; exit 2; }
	for n in defaults fleet3 fleet4; do
		case "$n" in
		defaults) set -- ;;
		fleet3) set -- "${FLEET3[@]}" ;;
		fleet4) set -- "${FLEET4[@]}" ;;
		esac
		render "$BASE_ROLES" "$T/$n.base.json" "$@" || { bad "render-role.py failed on the base tree ($n)"; continue; }
		out="$(python3 - "$T/$n.base.json" "$T/$n.json" <<'PY'
import json, sys
a, b = (json.load(open(p)) for p in sys.argv[1:])
problems, added = [], []
for k in sorted(set(a["variables"]) | set(b["variables"])):
    if k not in b["variables"]:
        problems.append("variable removed: " + k)
    elif k not in a["variables"]:
        added.append("variable " + k)
    elif a["variables"][k] != b["variables"][k]:
        problems.append("variable changed: " + k)
ta, tb = ({t["key"]: t for t in d["tasks"]} for d in (a, b))
for k in ta:
    if k not in tb:
        problems.append("task removed: " + k)
for k, y in tb.items():
    x = ta.get(k)
    if x is None:
        if y["items"]:
            problems.append("task added that renders %d item(s): %s" % (len(y["items"]), k))
        else:
            added.append("task " + k + " (renders nothing)")
        continue
    for f in ("action", "name", "loop", "keywords", "items"):
        if x.get(f) != y.get(f):
            problems.append("task %s: %s changed" % (k, f))
if [k for k in ta if k in tb] != [k for k in tb if k in ta]:
    problems.append("the task order changed")
print("\n".join(problems) if problems else "ok" + (" (added: %s)" % "; ".join(added) if added else ""))
PY
)"
		case "$out" in
		ok*) ok "$n: renders as the base does${out#ok}" ;;
		*) bad "$n: the role renders differently from the base" "$out" ;;
		esac
	done
fi

echo
echo "failed=$fails"
[ "$fails" -eq 0 ]
