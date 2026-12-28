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
# [C] the role's templates rendered for dev-operator: every .ctmpl is exactly one consul-template action
#     around the granted path and field, agent.hcl has one template stanza per render.
# [D] a bao dev server with the policy and AppRole taken from devworker-provision-job.yaml's own script, canned
#     values (NOT secrets) in the three paths, and the bao agent on the rendered agent.hcl: every file is
#     rendered byte-exact, 0600; the token reads nothing outside the grant; a missing field stops the agent.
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
for tool in ansible-playbook python3 bao pipx; do
	command -v "$tool" >/dev/null 2>&1 || { echo "FATAL: $tool not found"; exit 2; }
done
python3 -c 'import yaml' 2>/dev/null || { echo "FATAL: python3 lacks PyYAML"; exit 2; }
[ "$(id -u)" = 0 ] || { echo "FATAL: run as root in a throwaway container"; exit 2; }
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
	for want in "dev_worker : Install base packages" "dev_operator : Fetch the single-binary tools" \
		"openbao_agent : " "dev_operator : Lay down the bao agent config" "dev_operator : Link the admin set"; do
		grep -qF "$want" <<<"$out" || bad "--list-tasks lacks '$want'"
	done
	# No task of a fleet-only dev_worker file: every task name that is in such a file and in no imported one must be
	# absent (scripts/tests/test_dev_operator_role.py holds which files are which).
	printf '%s\n' "$out" >"$T/list-tasks.txt"
	python3 - "$ANSIBLE_DIR/roles/dev_worker/tasks" "$T/list-tasks.txt" <<'PY' || fails=$((fails + 1))
import pathlib, sys, yaml
tasks, listed = pathlib.Path(sys.argv[1]), open(sys.argv[2]).read()
fleet = ["ttyd_caddy", "web_gate", "image_paste", "cloudflared", "dashboard", "cpu_priority", "jobs", "herdr", "restic",
         "sshd", "git_identity", "git_forge", "openbao", "openbao_switch", "openbao_rollback", "pin_gitea_username",
         "registry_login", "qwen_agent", "subagents", "firewall"]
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
mkdir -p "$T/etc" "$T/home" "$T/run"
cat >"$T/render.yml" <<EOF
- hosts: dev-operator
  connection: local
  gather_facts: false
  vars:
    dev_operator_admin_user: root
    dev_operator_admin_home: "$T/home"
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
hcl = open(f"{t}/etc/agent.hcl").read()
if hcl.count("template {") != len(renders) or hcl.count("error_on_missing_key = true") != len(renders):
    print("  FAIL: agent.hcl does not have one checked template stanza per render"); bad += 1
if "{{" in hcl or "{%" in hcl:
    print("  FAIL: agent.hcl carries template markup"); bad += 1
print("  PASS: every .ctmpl is one granted read; agent.hcl has one stanza per render" if not bad else "")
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
bao kv put -mount=af operator-hosts/dev-operator gitea_pat="canned-pat
" kubeconfig=@"$T/in-kubeconfig" talosconfig=@"$T/in-talosconfig" sops_age_key=@"$T/in-age" \
	pve_ssh_private_key=@"$T/in-ssh" >/dev/null || bad "kv put operator-hosts"
bao kv put -mount=af estate/proxmox root_password=canned-root api_token='root@pam!tofu=canned-uuid' >/dev/null || bad "kv put proxmox"
bao kv put -mount=af estate/cloudflare api_token=canned-cf >/dev/null || bad "kv put cloudflare"
bao kv put -mount=af dev-workers/common gitea_pat=not-for-the-operator >/dev/null || bad "kv put dev-workers"
bao kv put -mount=af estate/unifi api_key=not-for-the-operator >/dev/null || bad "kv put unifi"
bao read -field=role_id auth/approle/role/dev-operator/role-id >"$T/etc/role-id" || bad "role-id"
bao write -f -field=secret_id auth/approle/role/dev-operator/secret-id >"$T/etc/secret-id" || bad "secret-id"
# The rendered agent.hcl, pointed at the dev server and the scratch tree (the only edits).
sed -e "s#https://openbao.lan.chifor.me:30820#http://127.0.0.1:8200#" -e '/ca_cert/d' \
	-e "s#/etc/openbao-agent/#$T/etc/#g" -e "s#/run/openbao-agent/#$T/run/#g" "$T/etc/agent.hcl" >"$T/agent.hcl"
run_agent() { # wait until every file exists or the agent exits; leaves AGENT_RC (or "running")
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
import json, os, stat, sys
t = sys.argv[1]
want = {
    "git-credentials": "https://workstation-bot:canned-pat@git.chifor.me\n",
    "kubeconfig": open(f"{t}/in-kubeconfig").read() + "\n",
    "talosconfig": open(f"{t}/in-talosconfig").read() + "\n",
    "age-key": open(f"{t}/in-age").read() + "\n",
    "ssh-key": open(f"{t}/in-ssh").read() + "\n",
    "tfvars": 'pve_api_token    = "root@pam!tofu=canned-uuid"\npve_ssh_key_path = "%s/home/.ailab-admin/pve-ssh-key"\n' % t,
    "token": "canned-cf\n",
}
bad = 0
for r in json.load(open(f"{t}/renders.json")):
    try:
        got, st = open(r["dest"]).read(), os.stat(r["dest"])
    except OSError as e:
        print(f"  FAIL: {r['dest']} not rendered ({e})"); bad += 1; continue
    if got != want[r["check"]]:
        print(f"  FAIL: {r['dest']} is {got!r}, not {want[r['check']]!r}"); bad += 1
    if stat.S_IMODE(st.st_mode) != 0o600:
        print(f"  FAIL: {r['dest']} mode {oct(stat.S_IMODE(st.st_mode))}"); bad += 1
print("  PASS: every admin file rendered byte-exact, 0600" if not bad else "")
sys.exit(1 if bad else 0)
PY
[ -s "$T/run/token" ] || bad "no token in the sink" "$(tail -n 20 "$T/agent.log")"
TOKEN="$(cat "$T/run/token" 2>/dev/null)"
for p in af/data/dev-workers/common af/data/estate/unifi af/metadata/operator-hosts/dev-operator; do
	if BAO_TOKEN="$TOKEN" bao read "$p" >/dev/null 2>&1; then bad "the operator token reads $p"; else ok "the operator token cannot read $p"; fi
done
if BAO_TOKEN="$TOKEN" bao list af/metadata/ >/dev/null 2>&1; then bad "the operator token lists the mount"; else ok "the operator token cannot list the mount"; fi
if BAO_TOKEN="$TOKEN" bao kv put -mount=af operator-hosts/dev-operator x=y >/dev/null 2>&1; then bad "the operator token writes its document"; else ok "the operator token cannot write"; fi
if BAO_TOKEN="$TOKEN" bao token lookup -format=json | python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]; sys.exit(0 if d["policies"]==["default","dev-operator"] and d["period"]==259200 and d["explicit_max_ttl"]==2592000 else 1)'; then
	ok "periodic 72h token, 720h cap, policy dev-operator"
else
	bad "token shape" "$(BAO_TOKEN="$TOKEN" bao token lookup 2>&1 | grep -E 'policies|period|explicit_max_ttl')"
fi
# A field taken away: the agent must stop, not write "<no value>" into a file.
rm -f "$T/home/.git-credentials"
bao kv put -mount=af operator-hosts/dev-operator kubeconfig=@"$T/in-kubeconfig" talosconfig=@"$T/in-talosconfig" \
	sops_age_key=@"$T/in-age" pve_ssh_private_key=@"$T/in-ssh" >/dev/null || bad "kv put without gitea_pat"
run_agent missing
if [ "$AGENT_RC" != running ] && [ "$AGENT_RC" != 0 ] && [ ! -e "$T/home/.git-credentials" ]; then
	ok "a missing field stops the agent (rc $AGENT_RC) and writes no file"
else
	bad "a missing field did not stop the agent (rc $AGENT_RC)" "$(grep -i -m3 'missing\|error' "$T/agent.log")"
fi

echo "[E] the admin set is linked into a checkout, a missing checkout is left alone, a file of its own is kept"
CO="$T/co"
mkdir -p "$CO/.git" "$CO/kubernetes/infra/_out" "$CO/tofu" "$CO/kubernetes/infra/runners" "$CO/kubernetes/infra/dev-workers" \
	"$CO/kubernetes/infra/agent-nodes" # no reviewers/: a checkout that lacks a module
echo "by hand" >"$CO/kubernetes/infra/_out/talosconfig"
cat >"$T/links.yml" <<EOF
- hosts: dev-operator
  connection: local
  gather_facts: false
  vars:
    dev_operator_admin_user: root
    dev_operator_admin_home: "$T/home"
    dev_operator_ailab_checkouts: ["$CO", "$T/not-cloned"]
  tasks:
    - ansible.builtin.import_role: { name: dev_operator, tasks_from: admin_links.yml }
EOF
for run in 1 2; do
	if out="$(ansible-playbook -i "dev-operator," -e ansible_python_interpreter=python3 "$T/links.yml" 2>&1)"; then
		ok "admin_links run $run"
	else
		bad "admin_links run $run" "$(tail -n 30 <<<"$out")"
	fi
done
grep -Eq 'changed=0 .*failed=0' <<<"$out" && ok "a second run changes nothing" || bad "the second admin_links run changed something" "$(grep -E 'changed:' <<<"$out" | head)"
python3 - "$T" "$CO" "$ROLE/defaults/main.yml" <<'PY' || fails=$((fails + 1))
import os, sys, yaml
t, co = sys.argv[1], sys.argv[2]
modules = yaml.safe_load(open(sys.argv[3]))["dev_operator_pve_tofu_modules"]
adm = f"{t}/home/.ailab-admin"
want = {f"{t}/home/.ssh/id_ed25519": f"{adm}/pve-ssh-key",
        f"{co}/kubernetes/infra/_out/kubeconfig": f"{adm}/kubeconfig",
        f"{co}/kubernetes/infra/_out/age.agekey": f"{adm}/age.agekey",
        f"{co}/kubernetes/infra/_out/talosctl-1142.exe": "/usr/local/lib/dev-operator/talosctl-v1.14.2/talosctl"}
want.update({f"{co}/{m}/zz-pve-credentials.auto.tfvars": f"{adm}/pve-credentials.auto.tfvars" for m in modules if m != "kubernetes/infra/reviewers"})
bad = 0
for link, target in want.items():
    if not os.path.islink(link) or os.readlink(link) != target:
        print(f"  FAIL: {link} is not a link to {target}"); bad += 1
own = f"{co}/kubernetes/infra/_out/talosconfig"
if os.path.islink(own) or open(own).read() != "by hand\n":
    print("  FAIL: a file put there by hand was replaced"); bad += 1
if os.path.lexists(f"{co}/kubernetes/infra/reviewers"):
    print("  FAIL: a missing module directory was created"); bad += 1
if os.path.exists(f"{t}/not-cloned"):
    print("  FAIL: a missing checkout was created"); bad += 1
if "03-dev-operator-admin.sh" not in open(f"{t}/home/.bashrc").read():
    print("  FAIL: ~/.bashrc does not source the profile"); bad += 1
print("  PASS: links, the kept file, the missing checkout, the shell profile" if not bad else "")
sys.exit(1 if bad else 0)
PY
# A key of the VM's own at ~/.ssh/id_ed25519, even a link and even a dangling one, is never replaced.
ln -sfn /nowhere/own-key "$T/home/.ssh/id_ed25519"
if out="$(ansible-playbook -i "dev-operator," -e ansible_python_interpreter=python3 "$T/links.yml" 2>&1)" &&
	[ "$(readlink "$T/home/.ssh/id_ed25519")" = /nowhere/own-key ]; then
	ok "an existing ~/.ssh/id_ed25519 (a dangling link) is left alone"
else
	bad "an existing ~/.ssh/id_ed25519 was replaced (now $(readlink "$T/home/.ssh/id_ed25519"))" "$(tail -n 20 <<<"$out")"
fi

[ "$fails" = 0 ] && { echo "test-dev-operator: OK"; exit 0; }
echo "test-dev-operator: FAIL ($fails)"
exit 1
