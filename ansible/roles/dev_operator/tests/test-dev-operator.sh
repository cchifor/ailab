#!/usr/bin/env bash
# The dev_operator role under the REAL ansible-core and a REAL bao agent, in a throwaway container.
#
# WHY: the role's two risks are invisible to a YAML parse. (1) The operator tools come from a manifest through a
# lookup, are fetched by URL and checked by sha256, and each must answer with its pinned version: only a real
# converge shows a wrong URL, a wrong checksum, a wrong tarball member or a probe that does not match. (2) The
# admin set is rendered by consul-template markup inside Jinja: a quoting slip renders "<no value>", a stray
# byte lands in a kubeconfig, and a policy that misses a path takes the whole agent down. Only a bao agent
# rendering the role's own templates under the provision Job's own policy shows that.
#
# [A] dev-operator.yml: --syntax-check and --list-tasks against the real inventory (no host is contacted).
# [B] tasks/admin_tools.yml converged on this container twice: every tool installed, linked and answering with
#     its pinned version; the second run changes nothing.
# [C] the role's templates rendered for dev-operator (admin user c4, a real user here): every .ctmpl is exactly
#     one consul-template action around a field of the operator's own document; agent.hcl's stanzas are the
#     render list's sources and FIXED destinations in /var/lib/ailab-admin, with no command and no owner.
# [D] a bao dev server with the policy and AppRole taken from devworker-provision-job.yaml's own script, canned
#     values (NOT secrets) in the operator's document (and in the paths it must not reach), and the bao agent,
#     as root, on the rendered agent.hcl: every file is rendered byte-exact, a regular file, 0640, owner root,
#     group c4, in a root:c4 2750 directory; as c4: every file reads, and nothing can be written, chmodded,
#     moved, removed, linked or `git init`ed there; another user reads nothing; the token reads nothing outside
#     its one grant (af/estate/proxmox and af/estate/cloudflare included); the probe and verification bodies of
#     tasks/openbao.yml print codes only, whatever they read; a missing field stops the agent; codex's router-key
#     helper (dev_worker's file variant, at the key file group_vars/operators.yml names) prints the rendered key
#     alone as c4, and nothing to another user.
# [E] tasks/admin_links.yml as c4, twice, after the render (every run but the VM's first): links into a
#     checkout and the home, each a link and c4's; every rendered file still root:c4 0640 (no file task follows
#     a link); a missing checkout left alone, a file of its own kept, a linked ~/.bashrc left alone.
# [F] tasks/admin_paths.yml refuses any admin directory but /var/lib/ailab-admin (the home, a checkout,
#     '.', '..' and empty components, a destination below it), a symlinked admin directory or destination, one
#     c4 owns, a parent c4 owns or a group can write, a work tree around it (a .git directory or file), and a
#     group c4 or openbao-agent (the token's readers) with a member or primary-group user beyond what the role
#     makes; a home that is a git work tree passes, as it holds links only.
# [G] the message tasks of tasks/openbao.yml, run on canned results with a value among the lines: the failure
#     names files, paths, fields and reasons, and never the value.
#
# Run as root in a THROWAWAY container (it installs into /usr/local and runs a dev server on 127.0.0.1:8200).
# Needs ansible-playbook (ansible==14.0.0: community.general, community.sops), python3 with PyYAML, bao on
# PATH and network access to github.com for [B]. A missing tool FAILS the suite; nothing skips. Not wired into a
# workflow yet; run it by hand:
#   docker run --rm -v "$PWD:/repo:ro" -v /path/to/bao:/usr/local/bin/bao:ro python:3.12-slim bash -c \
#     'pip install -q ansible==14.0.0 && cp -a /repo /work && bash /work/ansible/roles/dev_operator/tests/test-dev-operator.sh'
# (bao: docker cp it out of the openbao Job image, quay.io/openbao/openbao, /usr/bin/bao.)
#
# Usage: bash ansible/roles/dev_operator/tests/test-dev-operator.sh   (exit 0 = pass)
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROLE="$(cd "$HERE/.." && pwd)"
ANSIBLE_DIR="$(cd "$ROLE/../.." && pwd)"
REPO="$(cd "$ANSIBLE_DIR/.." && pwd)"
JOB="$REPO/kubernetes/apps/infrastructure/security/openbao/devworker-provision-job.yaml"
for tool in ansible-playbook python3 bao pipx useradd userdel groupadd getent realpath install runuser gpasswd git; do
	command -v "$tool" >/dev/null 2>&1 || { echo "FATAL: $tool not found"; exit 2; }
done
python3 -c 'import yaml' 2>/dev/null || { echo "FATAL: python3 lacks PyYAML"; exit 2; }
[ "$(id -u)" = 0 ] || { echo "FATAL: run as root in a throwaway container"; exit 2; }
[ -x /usr/local/bin/bao ] || { echo "FATAL: the probe body runs /usr/local/bin/bao; mount bao there"; exit 2; }
# The VM's admin user, for real: the agent (root) hands each file to c4, and the checks read the owner back.
id c4 >/dev/null 2>&1 || useradd -m -s /bin/bash c4 || { echo "FATAL: cannot create the user c4"; exit 2; }
[ "$(getent passwd c4 | cut -d: -f6)" = /home/c4 ] && [ -d /home/c4 ] && [ ! -e /home/c4/.git ] && [ ! -e /var/lib/ailab-admin ] ||
	{ echo "FATAL: c4 needs a fresh /home/c4 and no /var/lib/ailab-admin (this test writes both)"; exit 2; }
T="$(mktemp -d)"
SERVER=""
trap '[ -z "$SERVER" ] || kill "$SERVER" 2>/dev/null; rm -rf "$T"' EXIT
fails=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; fails=$((fails + 1)); [ -z "${2:-}" ] || printf '    %s\n' "$2"; }
export ANSIBLE_CONFIG="$ANSIBLE_DIR/ansible.cfg" ANSIBLE_ROLES_PATH="$ANSIBLE_DIR/roles" ANSIBLE_NOCOLOR=1
export ANSIBLE_LOCALHOST_WARNING=false ANSIBLE_INVENTORY_UNPARSED_WARNING=false

echo "[A] dev-operator.yml parses and lists its tasks"
cd "$ANSIBLE_DIR" || exit 2
if out="$(ansible-playbook --syntax-check dev-operator.yml 2>&1)"; then ok "syntax-check"; else bad "syntax-check" "$out"; fi
if out="$(ansible-playbook --list-hosts dev-operator.yml 2>&1)" && grep -q 'hosts (1)' <<<"$out" && grep -qw dev-operator <<<"$out"; then
	ok "targets dev-operator alone"
else
	bad "--list-hosts is not dev-operator alone" "$out"
fi
if out="$(ansible-playbook --list-tasks dev-operator.yml 2>&1)"; then
	before=$fails
	# The dashboard: the operator VM starts its tmux sessions like a dev worker (owner, 2026-12-29).
	for want in "dev_worker : Install base packages" "dev_worker : Enable + start claude-dashboard" \
		"dev_operator : Fetch the single-binary tools" \
		"openbao_agent : " "dev_operator : Lay down the bao agent config" "dev_operator : Link the admin set"; do
		grep -qF "$want" <<<"$out" || bad "--list-tasks lacks '$want'"
	done
	# No task of a fleet-only dev_worker file: every task name that is in such a file and in no imported one must be
	# absent (scripts/tests/test_dev_operator_role.py holds which files are which).
	printf '%s\n' "$out" >"$T/list-tasks.txt"
	python3 - "$ANSIBLE_DIR/roles/dev_worker/tasks" "$T/list-tasks.txt" <<'PY' || fails=$((fails + 1))
import pathlib, sys, yaml
tasks, listed = pathlib.Path(sys.argv[1]), open(sys.argv[2]).read()
fleet = ["ttyd_caddy", "web_gate", "image_paste", "cloudflared", "cpu_priority", "jobs", "herdr", "restic",
         "sshd", "git_identity", "git_forge", "openbao", "openbao_switch", "openbao_rollback", "pin_gitea_username",
         "registry_login", "qwen_agent", "subagents", "firewall", "github_credential"]
def names(path):
    out, todo = set(), list(yaml.safe_load(path.read_text()) or [])
    while todo:
        t = todo.pop()
        if isinstance(t, dict):
            if t.get("name"):
                out.add(t["name"])
            for k in ("block", "rescue", "always"):
                todo += t.get(k) or []
    return out
imported = set().union(*(names(p) for p in tasks.glob("*.yml") if p.stem not in fleet and p.stem != "main"))
bad = 0
for f in fleet:
    for n in sorted(names(tasks / f"{f}.yml") - imported):
        if f"dev_worker : {n}\t" in listed or listed.rstrip().endswith(f"dev_worker : {n}"):
            print(f"  FAIL: --list-tasks runs dev_worker/tasks/{f}.yml ('{n}')"); bad += 1
sys.exit(1 if bad else 0)
PY
	[ "$fails" = "$before" ] && ok "--list-tasks: the tool set, the operator tasks, no fleet file"
else
	bad "--list-tasks" "$out"
fi

echo "[B] the operator tools converge, answer with their pinned versions, and a rerun changes nothing"
cat >"$T/tools.yml" <<'EOF'
- hosts: localhost
  connection: local
  gather_facts: false
  vars:
    dev_operator_admin_user: root
  tasks:
    - ansible.builtin.import_role: { name: dev_operator, tasks_from: admin_tools.yml }
EOF
if out="$(ansible-playbook -i localhost, "$T/tools.yml" 2>&1)"; then ok "first converge"; else bad "first converge" "$(tail -n 30 <<<"$out")"; fi
if out="$(ansible-playbook -i localhost, "$T/tools.yml" 2>&1)" && grep -Eq 'changed=0 .*failed=0' <<<"$out"; then
	ok "second converge changed nothing"
else
	bad "second converge is not changed=0" "$(grep -E 'changed:|PLAY RECAP|ok=' <<<"$out" | tail -n 10)"
fi
python3 - "$ROLE/files/operator-tool-manifest.json" <<'PY' || fails=$((fails + 1))
import json, os, subprocess, sys
m = json.load(open(sys.argv[1]))["tools"]
bad = 0
for name, t in m.items():
    for b in t["bins"]:
        link = f"/usr/local/bin/{b['name']}"
        want = f"/usr/local/lib/dev-operator/{name}-{t['version']}/{b['path']}"
        if os.path.realpath(link) != want or not os.access(link, os.X_OK):
            print(f"  FAIL: {link} -> {os.path.realpath(link)}, not the executable {want}"); bad += 1
    p = subprocess.run(t["probe"]["command"], capture_output=True, text=True)
    print(f"    {name}: {(p.stdout + p.stderr).strip().splitlines()[:2]}")
    if p.returncode or t["probe"]["expect"].replace("{version}", t["version"]) not in p.stdout + p.stderr:
        print(f"  FAIL: {name} does not answer with {t['version']}"); bad += 1
p = subprocess.run([os.path.expanduser("~/.local/bin/ansible-community"), "--version"], capture_output=True, text=True)
print(f"    ansible: {p.stdout.strip()}")
import yaml
want = yaml.safe_load(open(os.path.join(os.path.dirname(sys.argv[1]), "..", "defaults", "main.yml")))["dev_operator_ansible_version"]
if f"Ansible community version {want}" not in p.stdout:
    print(f"  FAIL: the admin user's ansible is not {want}"); bad += 1
print("  PASS: every tool linked and at its pinned version, ansible at its pin" if not bad else "")
sys.exit(1 if bad else 0)
PY

echo "[C] the templates render for dev-operator"
mkdir -p "$T/etc" "$T/run"
cat >"$T/render.yml" <<EOF
- hosts: dev-operator
  connection: local
  gather_facts: false
  vars:
    dev_operator_admin_user: c4
  tasks:
    # Brings the role's defaults into the play (an import is resolved when the play is parsed); runs nothing.
    - name: The role's defaults
      ansible.builtin.import_role: { name: dev_operator, tasks_from: firewall.yml }
      when: false
    - name: Render every .ctmpl
      ansible.builtin.template:
        src: "$ROLE/templates/{{ item.template }}"
        dest: "$T/etc/{{ item.ctmpl }}"
        mode: "0640"
      loop: "{{ dev_operator_admin_renders }}"
    - name: Render agent.hcl
      ansible.builtin.template:
        src: "$ROLE/templates/openbao-agent.hcl.j2"
        dest: "$T/etc/agent.hcl"
        mode: "0640"
    - name: Write the renders list for the checks
      ansible.builtin.copy:
        content: "{{ dev_operator_admin_renders | to_json }}"
        dest: "$T/renders.json"
        mode: "0644"
EOF
if out="$(ansible-playbook -i "dev-operator," -e ansible_python_interpreter=python3 "$T/render.yml" 2>&1)"; then
	ok "templates render"
else
	bad "templates do not render" "$(tail -n 30 <<<"$out")"
fi
python3 - "$T" <<'PY' || fails=$((fails + 1))
import json, re, sys
t = sys.argv[1]
renders = json.load(open(f"{t}/renders.json"))
bad = 0
for r in renders:
    text = open(f"{t}/etc/{r['ctmpl']}").read()
    head = '{{ with secret "%s" }}' % r["path"]
    if not text.startswith(head) or text.count("{{ with secret") != 1 or ".Data.data.%s" % r["field"] not in text:
        print(f"  FAIL: {r['ctmpl']} is not one read of {r['path']} field {r['field']}: {text!r}"); bad += 1
    if "{#" in text or "{%" in text:
        print(f"  FAIL: {r['ctmpl']} carries Jinja markup: {text!r}"); bad += 1
    if r["path"] != "af/data/operator-hosts/dev-operator":
        print(f"  FAIL: {r['ctmpl']} reads {r['path']}, not the operator's own document"); bad += 1
    if not re.fullmatch(r"/var/lib/ailab-admin/[a-z0-9][a-z0-9.-]*", r["dest"]):
        print(f"  FAIL: {r['dest']} is not a file of the fixed admin directory"); bad += 1
hcl = open(f"{t}/etc/agent.hcl").read()
stanzas = re.findall(r'(?m)^template \{\n  source += "([^"]+)"\n  destination += "([^"]+)"\n  perms += "0640"\n  error_on_missing_key = true\n\}$', hcl)
if hcl.count("template {") != len(renders) or sorted(stanzas) != sorted(("/etc/openbao-agent/" + r["ctmpl"], r["dest"]) for r in renders):
    print(f"  FAIL: agent.hcl's stanzas are not the render list's sources and destinations: {stanzas}"); bad += 1
if re.search(r"(?m)^\s*(command|exec|user|group)\s*=", hcl):
    print("  FAIL: agent.hcl runs a command or sets an owner"); bad += 1
if "{{" in hcl or "{%" in hcl:
    print("  FAIL: agent.hcl carries template markup"); bad += 1
print("  PASS: every .ctmpl is one read of the operator's document; agent.hcl has one fixed stanza per render" if not bad else "")
sys.exit(1 if bad else 0)
PY

echo "[D] a bao agent renders the admin set under the provision Job's own policy"
export BAO_ADDR=http://127.0.0.1:8200 BAO_TOKEN=root
bao server -dev -dev-root-token-id=root -dev-listen-address=127.0.0.1:8200 >"$T/server.log" 2>&1 &
SERVER=$!
for _ in $(seq 1 40); do bao status >/dev/null 2>&1 && break; sleep 0.25; done
bao status >/dev/null 2>&1 || { bad "dev server did not start" "$(tail -n 5 "$T/server.log")"; echo "test-dev-operator: FAIL ($fails)"; exit 1; }
bao secrets enable -path=af kv-v2 >/dev/null && bao auth enable approle >/dev/null || bad "cannot set up the dev server"
# The dev-operator block of the Job's own script, run as written (policy + role).
python3 - "$JOB" >"$T/block.sh" <<'PY'
import re, sys, yaml
docs = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d]
script = next(d for d in docs if d.get("kind") == "ConfigMap")["data"]["provision.sh"]
m = re.search(r"(?ms)^host=dev-operator\n.*?secret_id_num_uses=0\n", script)
print(m.group(0) if m else "exit 1")
PY
if sh -eu "$T/block.sh" >/dev/null 2>&1; then ok "the Job's dev-operator block runs"; else bad "the Job's dev-operator block fails" "$(cat "$T/block.sh")"; fi
# Canned values, made up here; shaped like the real ones so the agent and the checks see the same kinds.
printf 'apiVersion: v1\nkind: Config\nclusters: [{name: ai, cluster: {server: "https://192.0.2.1:6443"}}]\nusers: [{name: admin, user: {token: canned}}]\ncontexts: [{name: admin@ai, context: {cluster: ai, user: admin}}]\ncurrent-context: admin@ai\n' >"$T/in-kubeconfig"
printf 'context: ai\ncontexts:\n  ai:\n    endpoints: [192.0.2.1]\n' >"$T/in-talosconfig"
printf '# created: canned\n# public key: age1canned\nAGE-SECRET-KEY-1CANNEDCANNEDCANNED\n' >"$T/in-age"
printf -- '-----BEGIN OPENSSH PRIVATE KEY-----\ncanned\n-----END OPENSSH PRIVATE KEY-----\n' >"$T/in-ssh"
# The eight fields of the runbook's table, the tokens with the newline a copy through a file may carry.
put_doc() { # [field to leave out]
	local args=(gitea_pat="canned-pat
" kubeconfig=@"$T/in-kubeconfig" talosconfig=@"$T/in-talosconfig" sops_age_key=@"$T/in-age"
		pve_ssh_private_key=@"$T/in-ssh" pve_api_token='root@pam!tofu=canned-uuid
' cloudflare_api_token="canned-cf
" llm_router_codex_key="lrk_canned
") a keep=()
	for a in "${args[@]}"; do [ "${a%%=*}" = "${1:-}" ] || keep+=("$a"); done
	bao kv put -mount=af operator-hosts/dev-operator "${keep[@]}" >/dev/null
}
put_doc || bad "kv put operator-hosts"
# What the old policy granted, and what no operator grant may reach: present here so a read would succeed.
bao kv put -mount=af estate/proxmox root_password=canned-root api_token='root@pam!tofu=canned-uuid' >/dev/null || bad "kv put proxmox"
bao kv put -mount=af estate/cloudflare api_token=canned-cf >/dev/null || bad "kv put cloudflare"
bao kv put -mount=af dev-workers/common gitea_pat=not-for-the-operator >/dev/null || bad "kv put dev-workers"
bao kv put -mount=af estate/unifi api_key=not-for-the-operator >/dev/null || bad "kv put unifi"
bao read -field=role_id auth/approle/role/dev-operator/role-id >"$T/etc/role-id" || bad "role-id"
bao write -f -field=secret_id auth/approle/role/dev-operator/secret-id >"$T/etc/secret-id" || bad "secret-id"
# As tasks/openbao.yml leaves it: the fixed admin directory root:c4 2750 (setgid).
install -d -o root -g c4 -m 2750 /var/lib/ailab-admin
# The rendered agent.hcl, pointed at the dev server and the scratch tree (the only edits).
sed -e "s#https://openbao.lan.chifor.me:30820#http://127.0.0.1:8200#" -e '/ca_cert/d' \
	-e "s#/etc/openbao-agent/#$T/etc/#g" -e "s#/run/openbao-agent/#$T/run/#g" "$T/etc/agent.hcl" >"$T/agent.hcl"
run_agent() { # wait until every file exists, or the agent exits; leaves AGENT_RC (or "running")
	env -u BAO_TOKEN bao agent -config="$T/agent.hcl" >"$T/agent.log" 2>&1 &
	local pid=$! n
	AGENT_RC=running
	for n in $(seq 1 60); do
		if ! kill -0 "$pid" 2>/dev/null; then wait "$pid"; AGENT_RC=$?; return; fi
		[ "$1" = render ] && python3 -c 'import json,os,sys; sys.exit(0 if all(os.path.exists(r["dest"]) for r in json.load(open(sys.argv[1]))) else 1)' "$T/renders.json" && sleep 1 && break
		sleep 0.5
	done
	kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null
}
run_agent render
python3 - "$T" <<'PY' || fails=$((fails + 1))
import json, os, pwd, stat, sys
t = sys.argv[1]
c4 = pwd.getpwnam("c4")
want = {
    "git-credentials": "https://workstation-bot:canned-pat@git.chifor.me\n",
    "kubeconfig": open(f"{t}/in-kubeconfig").read() + "\n",
    "talosconfig": open(f"{t}/in-talosconfig").read() + "\n",
    "age-key": open(f"{t}/in-age").read() + "\n",
    "ssh-key": open(f"{t}/in-ssh").read() + "\n",
    "tfvars": 'pve_api_token    = "root@pam!tofu=canned-uuid"\npve_ssh_key_path = "/var/lib/ailab-admin/pve-ssh-key"\n',
    "token": "canned-cf\n",
}
# Two renders share the `token` check; the router key's file is told apart by its destination.
want_by_dest = {"/var/lib/ailab-admin/llm-router-key": "lrk_canned\n"}
bad = 0
for r in json.load(open(f"{t}/renders.json")):
    try:
        got, st = open(r["dest"]).read(), os.lstat(r["dest"])
    except OSError as e:
        print(f"  FAIL: {r['dest']} not rendered ({e})"); bad += 1; continue
    expect = want_by_dest.get(r["dest"], want[r["check"]])
    if got != expect:
        print(f"  FAIL: {r['dest']} is {got!r}, not {expect!r}"); bad += 1
    if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o640:
        print(f"  FAIL: {r['dest']} is not a regular file of mode 0640 ({oct(st.st_mode)})"); bad += 1
    if (st.st_uid, st.st_gid) != (0, c4.pw_gid):
        print(f"  FAIL: {r['dest']} is owned by {st.st_uid}:{st.st_gid}, not root:c4 (0:{c4.pw_gid})"); bad += 1
d = os.lstat("/var/lib/ailab-admin")
if (d.st_uid, d.st_gid, stat.S_IMODE(d.st_mode)) != (0, c4.pw_gid, 0o2750):
    print(f"  FAIL: the admin directory is {d.st_uid}:{d.st_gid} {oct(stat.S_IMODE(d.st_mode))}, not root:c4 2750"); bad += 1
print("  PASS: every admin file rendered byte-exact, a regular file, mode 0640, owner root, group c4" if not bad else "")
sys.exit(1 if bad else 0)
PY
# What c4 can and cannot do there, as c4: read every file; write, chmod, move, delete or add nothing, and move
# the directory nowhere. Another user reads nothing.
A=/var/lib/ailab-admin
as_c4() { runuser -u c4 -- sh -c "$1" >/dev/null 2>&1; }
before=$fails
for r in $(python3 -c 'import json,sys; [print(r["dest"]) for r in json.load(open(sys.argv[1]))]' "$T/renders.json"); do
	as_c4 "cat '$r'" || bad "c4 cannot read $r"
	runuser -u nobody -- sh -c "cat '$r'" >/dev/null 2>&1 && bad "another user reads $r"
done
for cmd in "echo x >>$A/kubeconfig" "chmod 0644 $A/kubeconfig" "mv $A/kubeconfig $A/k2" "rm -f $A/kubeconfig" \
	"ln -s /home/c4 $A/elsewhere" "ln -sfn /home/c4/work $A/kubeconfig" "mv $A /var/lib/ailab-admin-moved" \
	"cd $A && git init -q ." "mkdir $A/.git" "touch /var/lib/.git"; do
	as_c4 "$cmd" && bad "c4 can: $cmd"
done
[ "$(stat -c '%U:%G %a' $A/kubeconfig)" = "root:c4 640" ] && [ -d $A ] && [ ! -L $A ] && [ ! -e /var/lib/.git ] ||
	bad "c4 changed the admin directory ($(stat -c '%U:%G %a' $A/kubeconfig))"
[ "$fails" = "$before" ] && ok "c4 reads every file and can change, move or replace nothing; another user reads nothing"
# Codex's bearer: dev_worker's file helper, which group_vars/operators.yml selects with the key file it names, run as c4
# on the agent's render, prints the key alone; another user gets nothing.
KEYFILE="$(sed -n 's/^dev_worker_codex_router_key_file: //p' "$ANSIBLE_DIR/group_vars/operators.yml")"
sed -e "s#{{ dev_worker_codex_router_key_file }}#$KEYFILE#g" -e 's/{{ dev_worker_codex_router_[a-z_]* }}/x/g' \
	"$ANSIBLE_DIR/roles/dev_worker/templates/codex-router-key-file.j2" >"$T/codex-router-key" &&
	install -m 0755 "$T/codex-router-key" /usr/local/bin/codex-router-key || bad "cannot install the key helper"
if [ "$KEYFILE" = "$A/llm-router-key" ] && [ "$(runuser -u c4 -- /usr/local/bin/codex-router-key 2>/dev/null | od -An -c | tr -d ' \n')" = lrk_canned ]; then
	ok "the router-key helper, as c4, prints the rendered key alone"
else
	bad "the router-key helper does not print the rendered key (key file '$KEYFILE')"
fi
if out="$(runuser -u nobody -- /usr/local/bin/codex-router-key 2>/dev/null)" || [ -n "$out" ]; then
	bad "another user gets a key from the helper"
else
	ok "another user gets no key from the helper"
fi
[ -s "$T/run/token" ] || bad "no token in the sink" "$(tail -n 20 "$T/agent.log")"
TOKEN="$(cat "$T/run/token" 2>/dev/null)"
for p in af/data/estate/proxmox af/data/estate/cloudflare af/data/dev-workers/common af/data/estate/unifi \
	af/metadata/operator-hosts/dev-operator; do
	if BAO_TOKEN="$TOKEN" bao read "$p" >/dev/null 2>&1; then bad "the operator token reads $p"; else ok "the operator token cannot read $p"; fi
done
if BAO_TOKEN="$TOKEN" bao list af/metadata/ >/dev/null 2>&1; then bad "the operator token lists the mount"; else ok "the operator token cannot list the mount"; fi
if BAO_TOKEN="$TOKEN" bao kv put -mount=af operator-hosts/dev-operator x=y >/dev/null 2>&1; then bad "the operator token writes its document"; else ok "the operator token cannot write"; fi
if BAO_TOKEN="$TOKEN" bao token lookup -format=json | python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]; sys.exit(0 if d["policies"]==["default","dev-operator"] and d["period"]==259200 and d["explicit_max_ttl"]==2592000 else 1)'; then
	ok "periodic 72h token, 720h cap, policy dev-operator"
else
	bad "token shape" "$(BAO_TOKEN="$TOKEN" bao token lookup 2>&1 | grep -E 'policies|period|explicit_max_ttl')"
fi

# The two python bodies of tasks/openbao.yml that touch values, run as the tasks run them (stderr dropped): each
# prints code lines and nothing else, whatever it reads.
python3 - "$ROLE/tasks/openbao.yml" "$T" <<'PY' || bad "cannot extract the python bodies of tasks/openbao.yml"
import re, sys, yaml
def walk(ts):
    for t in ts or []:
        yield t
        for k in ("block", "rescue", "always"):
            yield from walk(t.get(k))
tasks = list(walk(yaml.safe_load(open(sys.argv[1]))))
for prefix, out in (("Probe every path and field", "probe"), ("Verify the agent is up", "verify")):
    task = next(t for t in tasks if t.get("name", "").startswith(prefix))
    body = re.search(r"<<'PY'[^\n]*\n(.*?)\nPY\n", task["ansible.builtin.shell"], re.S).group(1)
    open(f"{sys.argv[2]}/{out}-body.py", "w").write(body)
PY
CODES='^(OK|FIRST-START|FAIL (dir|token|internal|agent-[a-z]+)|FAIL [0-9]+ (read|field|missing|type|mode|shape))$'
codes_only() { # stdout of a body: every line a code, no canned value anywhere
	! grep -Evq "$CODES" <<<"$1" && ! grep -Eq 'canned|CANNED|tofu=|not-for-the-operator' <<<"$1"
}
mapfile -t VPAIRS < <(python3 -c 'import json,sys; [print(r["dest"] + "#" + r["check"]) for r in json.load(open(sys.argv[1]))]' "$T/renders.json")
mapfile -t PPAIRS < <(python3 -c 'import json,sys; [print(r["path"] + "#" + r["field"]) for r in json.load(open(sys.argv[1]))]' "$T/renders.json")
out="$(python3 "$T/verify-body.py" c4 "${VPAIRS[@]}" 2>/dev/null)"
[ "$out" = OK ] && ok "the verification passes on the agent's files" || bad "the verification does not pass on the agent's files" "$out"
# The same files, copied (owner and mode kept) and spoiled: a wrong mode, a wrong shape, a missing file.
install -d -o root -g c4 -m 2750 "$T/spoilt"
cp -a /var/lib/ailab-admin/kubeconfig /var/lib/ailab-admin/age.agekey "$T/spoilt/"
chmod 0644 "$T/spoilt/kubeconfig"
printf 'canned-value-but-no-key\n' >"$T/spoilt/age.agekey"
out="$(python3 "$T/verify-body.py" c4 "$T/spoilt/kubeconfig#kubeconfig" "$T/spoilt/age.agekey#age-key" "$T/spoilt/gone#token" 2>/dev/null)"
if [ "$out" = "$(printf 'FAIL 0 mode\nFAIL 1 shape\nFAIL 2 missing')" ] && codes_only "$out"; then
	ok "the verification names a bad file by index and reason only"
else
	bad "the verification output is not three codes" "$(sed 's/canned.*/<value>/' <<<"$out")"
fi
# A good file in a directory that is not root:c4 2750.
install -d -o root -g root -m 0755 "$T/spoilt-dir"
cp -a /var/lib/ailab-admin/cloudflare-api-token "$T/spoilt-dir/"
out="$(python3 "$T/verify-body.py" c4 "$T/spoilt-dir/cloudflare-api-token#token" 2>/dev/null)"
[ "$out" = "FAIL dir" ] && codes_only "$out" && ok "the verification refuses a directory that is not root:c4 2750" ||
	bad "the verification output for a loose directory is not FAIL dir" "$(sed 's/canned.*/<value>/' <<<"$out")"
# The probe reads with the agent's token from the sink path the task reads (a throwaway container's /run).
mkdir -p /run/openbao-agent && cp "$T/run/token" /run/openbao-agent/token
out="$(env -u BAO_TOKEN python3 "$T/probe-body.py" "${PPAIRS[@]}" 2>/dev/null)"
[ "$out" = OK ] && ok "the probe reads every path and field with the agent's token" || bad "the probe does not pass" "$out"
out="$(env -u BAO_TOKEN python3 "$T/probe-body.py" "${PPAIRS[0]}" af/data/estate/proxmox#root_password \
	af/data/operator-hosts/dev-operator#nope 2>/dev/null)"
if [ "$out" = "$(printf 'FAIL 1 read\nFAIL 2 field')" ] && codes_only "$out"; then
	ok "the probe names an ungranted path and a missing field by index and reason only"
else
	bad "the probe output is not two codes" "$(sed 's/canned.*/<value>/' <<<"$out")"
fi
rm -f /run/openbao-agent/token
out="$(env -u BAO_TOKEN python3 "$T/probe-body.py" "${PPAIRS[@]}" 2>/dev/null)"
[ "$out" = "FAIL token" ] && ok "the probe without a token says so" || bad "the probe without a token" "$out"

# A field taken away: the agent must stop, not write "<no value>" into a file.
rm -f /var/lib/ailab-admin/git-credentials
put_doc gitea_pat || bad "kv put without gitea_pat"
run_agent missing
if [ "$AGENT_RC" != running ] && [ "$AGENT_RC" != 0 ] && [ ! -e /var/lib/ailab-admin/git-credentials ]; then
	ok "a missing field stops the agent (rc $AGENT_RC) and writes no file"
else
	bad "a missing field did not stop the agent (rc $AGENT_RC)" "$(grep -i -m3 'missing\|error' "$T/agent.log")"
fi

# The full set back, so every link below has a rendered target (the step above took git-credentials away).
put_doc || bad "kv put restoring the document"
run_agent render
[ -e /var/lib/ailab-admin/git-credentials ] || bad "the admin set did not render again" "$(tail -n 5 "$T/agent.log")"

echo "[E] the admin set is linked into a checkout and the home as c4, twice, and no target changes hands"
# As on the VM: the admin user c4, its own home and a checkout it owns, the rendered files root:c4 0640. The links
# run AFTER the render here, which is every run but the first on the VM: a file task that followed a link would
# hand its target to c4.
CO=/home/c4/co
mkdir -p "$CO/.git" "$CO/kubernetes/infra/_out" "$CO/tofu" "$CO/kubernetes/infra/runners" "$CO/kubernetes/infra/dev-workers" \
	"$CO/kubernetes/infra/agent-nodes" # no reviewers/: a checkout that lacks a module
echo "by hand" >"$CO/kubernetes/infra/_out/talosconfig"
chown -R c4:c4 "$CO"
cat >"$T/links.yml" <<EOF
- hosts: dev-operator
  connection: local
  gather_facts: false
  vars:
    dev_operator_admin_user: c4
    dev_operator_ailab_checkouts: ["$CO", "/home/c4/not-cloned"]
  tasks:
    - ansible.builtin.import_role: { name: dev_operator, tasks_from: admin_links.yml }
EOF
links() { ansible-playbook -i "dev-operator," -e ansible_python_interpreter=python3 "$T/links.yml" 2>&1; }
for run in 1 2; do
	if out="$(links)"; then ok "admin_links run $run"; else bad "admin_links run $run" "$(tail -n 30 <<<"$out")"; fi
done
grep -Eq 'changed=0 .*failed=0' <<<"$out" && ok "a second run changes nothing" || bad "the second admin_links run changed something" "$(grep -E 'changed:' <<<"$out" | head)"
check_tree() { # every rendered file still root:c4 0640 in a root:c4 2750 directory; every link still a link, c4's
	python3 - "$CO" "$ROLE/defaults/main.yml" "$T/renders.json" "$1" <<'PY'
import json, os, pwd, stat, sys, yaml
co, modules, renders, label = sys.argv[1], yaml.safe_load(open(sys.argv[2]))["dev_operator_pve_tofu_modules"], json.load(open(sys.argv[3])), sys.argv[4]
c4 = pwd.getpwnam("c4")
adm = "/var/lib/ailab-admin"
want = {"/home/c4/.ssh/id_ed25519": f"{adm}/pve-ssh-key",
        "/home/c4/.git-credentials": f"{adm}/git-credentials",
        f"{co}/kubernetes/infra/_out/kubeconfig": f"{adm}/kubeconfig",
        f"{co}/kubernetes/infra/_out/age.agekey": f"{adm}/age.agekey",
        f"{co}/kubernetes/infra/_out/talosctl-1142.exe": "/usr/local/lib/dev-operator/talosctl-v1.14.2/talosctl"}
want.update({f"{co}/{m}/zz-pve-credentials.auto.tfvars": f"{adm}/pve-credentials.auto.tfvars" for m in modules if m != "kubernetes/infra/reviewers"})
bad = 0
for link, target in want.items():
    st = os.lstat(link) if os.path.lexists(link) else None
    if st is None or not stat.S_ISLNK(st.st_mode) or os.readlink(link) != target:
        print(f"  FAIL: {label}: {link} is not a link to {target}"); bad += 1
    elif st.st_uid != c4.pw_uid:
        print(f"  FAIL: {label}: the link {link} is not c4's"); bad += 1
for r in renders:
    st = os.lstat(r["dest"])
    if not stat.S_ISREG(st.st_mode) or (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) != (0, c4.pw_gid, 0o640):
        print(f"  FAIL: {label}: {r['dest']} is now {st.st_uid}:{st.st_gid} {oct(stat.S_IMODE(st.st_mode))}, not root:c4 0640"); bad += 1
d = os.lstat(adm)
if not stat.S_ISDIR(d.st_mode) or (d.st_uid, d.st_gid, stat.S_IMODE(d.st_mode)) != (0, c4.pw_gid, 0o2750):
    print(f"  FAIL: {label}: the admin directory is now {d.st_uid}:{d.st_gid} {oct(stat.S_IMODE(d.st_mode))}"); bad += 1
own = f"{co}/kubernetes/infra/_out/talosconfig"
if os.path.islink(own) or open(own).read() != "by hand\n":
    print(f"  FAIL: {label}: a file put there by hand was replaced"); bad += 1
if os.path.lexists(f"{co}/kubernetes/infra/reviewers"):
    print(f"  FAIL: {label}: a missing module directory was created"); bad += 1
if os.path.exists("/home/c4/not-cloned"):
    print(f"  FAIL: {label}: a missing checkout was created"); bad += 1
if "03-dev-operator-admin.sh" not in open("/home/c4/.bashrc").read():
    print(f"  FAIL: {label}: ~/.bashrc does not source the profile"); bad += 1
print(f"  PASS: {label}: every link a link and c4's, every target still root:c4 0640, the kept file, the profile" if not bad else "")
sys.exit(1 if bad else 0)
PY
}
check_tree "after two runs as c4" || fails=$((fails + 1))
# A key of the VM's own at ~/.ssh/id_ed25519, even a link and even a dangling one, is never replaced.
ln -sfn /nowhere/own-key /home/c4/.ssh/id_ed25519
if out="$(links)" && [ "$(readlink /home/c4/.ssh/id_ed25519)" = /nowhere/own-key ]; then
	ok "an existing ~/.ssh/id_ed25519 (a dangling link) is left alone"
else
	bad "an existing ~/.ssh/id_ed25519 was replaced (now $(readlink /home/c4/.ssh/id_ed25519))" "$(tail -n 20 <<<"$out")"
fi
ln -sfn /var/lib/ailab-admin/pve-ssh-key /home/c4/.ssh/id_ed25519 && chown -h c4:c4 /home/c4/.ssh/id_ed25519
# A ~/.bashrc that is a link (here into the admin directory) is left alone: lineinfile would write through it.
mv /home/c4/.bashrc "$T/bashrc-away"
ln -s /var/lib/ailab-admin/kubeconfig /home/c4/.bashrc
if out="$(links)" && grep -qF ".bashrc is a link" <<<"$out" && ! grep -q 03-dev-operator /var/lib/ailab-admin/kubeconfig; then
	ok "a ~/.bashrc that is a link is reported and left alone, its target unwritten"
else
	bad "a linked ~/.bashrc was written through" "$(tail -n 20 <<<"$out")"
fi
rm /home/c4/.bashrc && mv "$T/bashrc-away" /home/c4/.bashrc
check_tree "after the dangling key and the linked .bashrc" || fails=$((fails + 1))

echo "[F] the admin set lands only in the fixed directory, which c4 cannot move: other paths and loose trees are refused"
cat >"$T/paths.yml" <<'EOF'
- hosts: dev-operator
  connection: local
  gather_facts: false
  vars:
    dev_operator_admin_user: c4
  tasks:
    - ansible.builtin.import_role: { name: dev_operator, tasks_from: admin_paths.yml }
EOF
# JSON results: a refusal's stderr stays on one line (the YAML callback folds long lines).
paths() { ANSIBLE_CALLBACK_RESULT_FORMAT=json ansible-playbook -i "dev-operator," -e ansible_python_interpreter=python3 "$T/paths.yml" "$@" 2>&1; }
if out="$(paths)"; then ok "the role's own destinations pass"; else bad "the role's own destinations are refused" "$(tail -n 20 <<<"$out")"; fi
refused() { # name, text the refusal must carry, extra args...
	local name="$1" want="$2"; shift 2
	if out="$(paths "$@")"; then
		bad "$name was let through"
	elif grep -qF -- "$want" <<<"$out"; then
		ok "$name is refused"
	else
		bad "$name is refused without saying '$want'" "$(tail -n 20 <<<"$out")"
	fi
}
A=/var/lib/ailab-admin
MUST="The admin set must land in files directly in /var/lib/ailab-admin"
refused "a home that is a checkout (dev_operator_admin_home)" "$MUST" -e dev_operator_admin_home=/home/c4/work/home/ailab
refused "the admin directory in the home (dev_operator_admin_dir)" "$MUST" -e dev_operator_admin_dir=/home/c4/.ailab-admin
refused "a checkout as the admin directory" "$MUST" -e dev_operator_admin_dir=/home/c4/work/home/ailab/kubernetes/infra/_out
refused "a traversal in the admin directory" "$MUST" -e dev_operator_admin_dir=$A/..
refused "a traversal to the same directory" "$MUST" -e dev_operator_admin_dir=/var/lib/../lib/ailab-admin
refused "a traversal in a destination" "$MUST" -e dev_operator_pve_ssh_key_path=$A/../../../home/c4/work/home/ailab/kubernetes/infra/_out/k
refused "a './' component" "$MUST" -e dev_operator_pve_ssh_key_path=$A/./pve-ssh-key
refused "an empty component" "$MUST" -e dev_operator_pve_ssh_key_path=$A//pve-ssh-key
refused "a destination below the directory" "$MUST" -e dev_operator_pve_ssh_key_path=$A/sub/pve-ssh-key
# The host half: what only the host can tell.
mkdir -p /home/c4/work/home/ailab/.git
mv $A "$T/admin-away"
ln -s /home/c4/work/home/ailab $A
refused "an admin directory that is a link into a checkout" "$A is a symlink (to /home/c4/work/home/ailab)"
rm $A && mv "$T/admin-away" $A
chown c4 $A
refused "an admin directory c4 owns" "$A is not owned by root"
chown root $A && chmod 2750 $A # a chown may drop the setgid bit
chmod g+w /var/lib
refused "a parent a group can write" "/var/lib (a parent of $A) is writable by a group or by others (mode 775)"
chmod g-w /var/lib
chown c4 /var/lib
refused "a parent c4 owns" "/var/lib (a parent of $A) is not owned by root"
chown root /var/lib
mkdir /var/lib/.git
refused "an admin directory inside a work tree" "$A is inside the git work tree /var/lib"
rmdir /var/lib/.git
printf 'gitdir: /elsewhere\n' >$A/.git
refused "an admin directory that is a linked worktree (.git file)" "$A is inside the git work tree $A"
rm -f $A/.git
mv $A/kubeconfig "$T/kubeconfig-away"
ln -s /home/c4/work/home/ailab/kubeconfig $A/kubeconfig
refused "a destination that is a symlink" "$A/kubeconfig is a symlink"
rm $A/kubeconfig && mv "$T/kubeconfig-away" $A/kubeconfig
gpasswd -a nobody c4 >/dev/null
refused "a group c4 with another member" "group c4 has other members (nobody)"
gpasswd -d nobody c4 >/dev/null
# Group openbao-agent reads the agent's token. As the openbao_agent role leaves it: its system user, c4 the one
# member. That passes; one more member, or another user with it as the primary group, is refused.
groupadd --system openbao-agent && useradd --system -g openbao-agent -M -s /usr/sbin/nologin openbao-agent &&
	gpasswd -a c4 openbao-agent >/dev/null || bad "cannot make the openbao-agent group"
if out="$(paths)"; then ok "group openbao-agent as the role makes it passes"; else bad "group openbao-agent as the role makes it is refused" "$(tail -n 20 <<<"$out")"; fi
gpasswd -a nobody openbao-agent >/dev/null
refused "a group openbao-agent with another member" "group openbao-agent has members beyond c4 (nobody);"
gpasswd -d nobody openbao-agent >/dev/null
useradd -M -g openbao-agent -s /usr/sbin/nologin intruder
refused "another user whose primary group is openbao-agent" "group openbao-agent is the primary group of intruder (only"
userdel intruder
# Nothing is rendered into the home, so a home that is a work tree is no concern.
mkdir /home/c4/.git
if out="$(paths)"; then ok "a home that is a git work tree passes (it holds links only)"; else bad "a git home is refused" "$(tail -n 20 <<<"$out")"; fi
rm -rf /home/c4/.git
if out="$(paths)"; then ok "the role's own destinations pass again"; else bad "the clean tree is refused" "$(tail -n 20 <<<"$out")"; fi
[ "$(stat -c '%U:%G %a' $A)" = "root:c4 2750" ] && [ "$(stat -c '%U %a' /var/lib)" = "root 755" ] ||
	bad "phase F did not restore the tree ($(stat -c '%U:%G %a' $A), /var/lib $(stat -c '%U %a' /var/lib))"

echo "[G] a failed probe or verification names files, paths and fields, never what the task read"
# The tasks that turn the codes into a message, taken from tasks/openbao.yml as they are and run on canned results.
python3 - "$ROLE/tasks/openbao.yml" "$T" <<'PY' || bad "cannot extract the message tasks of tasks/openbao.yml"
import sys, yaml
def walk(ts):
    for t in ts or []:
        yield t
        for k in ("block", "rescue", "always"):
            yield from walk(t.get(k))
tasks = list(walk(yaml.safe_load(open(sys.argv[1]))))
def pick(*prefixes):
    return [next(t for t in tasks if t.get("name", "").startswith(p)) for p in prefixes]
defaults = {"name": "The role's defaults", "ansible.builtin.import_role": {"name": "dev_operator", "tasks_from": "firewall.yml"}, "when": False}
for out, picked in (("probe", pick("Keep only the probe's code lines", "Stop before changing the agent")),
                    ("verify", pick("Keep only the verification's code lines", "Fail with the files the agent did not render"))):
    play = [{"hosts": "dev-operator", "connection": "local", "gather_facts": False,
             "vars": {"dev_operator_admin_user": "c4"}, "tasks": [defaults, *picked]}]
    open(f"{sys.argv[2]}/msg-{out}.yml", "w").write(yaml.safe_dump(play, sort_keys=False))
PY
message() { # which (probe|verify), registered stdout lines as a JSON list
	local var=dev_operator_preflight
	[ "$1" = verify ] && var=dev_operator_verify
	printf '{"%s": {"stdout_lines": %s}}' "$var" "$2" >"$T/msg-vars.json"
	ansible-playbook -i "dev-operator," -e ansible_python_interpreter=python3 -e @"$T/msg-vars.json" "$T/msg-$1.yml" 2>&1
}
leak='"canned-secret-LEAK", "AGE-SECRET-KEY-1CANNED"'
says() { # name, output, rc, wanted texts...
	local name="$1" got="$2" rc="$3" w; shift 3
	if [ "$rc" = 0 ]; then bad "$name did not fail"; return; fi
	if grep -Eq 'canned-secret-LEAK|AGE-SECRET-KEY' <<<"$got"; then bad "$name shows what the task read" "$(grep -Ec 'LEAK|AGE-SECRET' <<<"$got") line(s)"; return; fi
	for w in "$@"; do grep -qF -- "$w" <<<"$got" || { bad "$name does not say '$w'" "$(grep -A3 'FAILED' <<<"$got" | head -n 8)"; return; }; done
	ok "$name names $# thing(s) and nothing it read"
}
out="$(message probe "[$leak, \"FAIL 6 field\", \"FAIL 0 read\", \"FAIL token\", \"FAIL 99 read\"]")"; rc=$?
says "the probe's message" "$out" "$rc" "af/data/operator-hosts/dev-operator field cloudflare_api_token: the field is missing" \
	"af/data/operator-hosts/dev-operator field gitea_pat: the document cannot be read" "The agent token is missing or empty."
out="$(message probe "[$leak]")"; rc=$?
says "the probe's message without a code" "$out" "$rc" "The probe gave no result (output withheld)."
if out="$(message probe '["OK"]')"; then ok "a probe that passed stops nothing"; else bad "a probe that passed stops the run" "$(tail -n 10 <<<"$out")"; fi
if out="$(message probe '["FIRST-START"]')"; then ok "a first start stops nothing"; else bad "a first start stops the run" "$(tail -n 10 <<<"$out")"; fi
out="$(message verify "[$leak, \"FAIL dir\", \"FAIL 3 shape\", \"FAIL 1 mode\", \"FAIL agent-looping\", \"FAIL 42 missing\"]")"; rc=$?
says "the verification's message" "$out" "$rc" "/var/lib/ailab-admin/age.agekey: not the shape of its kind (content not shown)" \
	"/var/lib/ailab-admin/kubeconfig: not mode 0640, owner root, group c4" "openbao-agent is restart-looping" \
	"not in the list (output withheld)" "the admin directory is not a root:c4 directory of mode 2750"
out="$(message verify "[$leak]")"; rc=$?
says "the verification's message without a code" "$out" "$rc" "The verification gave no result (output withheld)."
if out="$(message verify '["OK"]')"; then ok "a verification that passed stops nothing"; else bad "a verification that passed fails the run" "$(tail -n 10 <<<"$out")"; fi

[ "$fails" = 0 ] && { echo "test-dev-operator: OK"; exit 0; }
echo "test-dev-operator: FAIL ($fails)"
exit 1
