#!/bin/bash
# Renders ansible/roles/registry_zot/templates/config.json.j2 under the REAL Ansible and requires the result to be the
# same JSON as the plain-jinja2 render that scripts/tests/test_registry_zot_retention.py checks in depth.
#
# Why: the unit tests render with plain jinja2, and Ansible's templating differs in places. On 2026-12-01 a macro
# whose output was compared with '' rendered correctly under jinja2 but made EVERY scoped accessControl entry drop
# ci's delete under ansible-core 2.21; only `--check` on the live play showed it. This turns that whole class of
# divergence into a CI failure. Pinned to the ansible-core the operator applies with (pipx, `ansible --version`);
# bump it together with the workstation's.
# Requires python3 with venv and network access to PyPI. Exit non-zero on any difference.
set -euo pipefail
ANSIBLE_CORE="2.21.0"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PY=python3; command -v python3 >/dev/null 2>&1 || PY=python
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
"$PY" -m venv "$WORK/venv"
VPY="$WORK/venv/bin/python"; [ -x "$VPY" ] || VPY="$WORK/venv/Scripts/python.exe"
"$VPY" -m pip install --quiet --disable-pip-version-check "ansible-core==$ANSIBLE_CORE" pyyaml
ABIN="$(dirname "$VPY")"

cat > "$WORK/render.yml" <<'YML'
- hosts: localhost
  connection: local
  gather_facts: false
  vars_files:
    - "{{ repo }}/ansible/roles/registry_zot/defaults/main.yml"
  vars:
    # Dummy values for the two secrets the template embeds: test_registry_zot_retention.py's _EXTRA_VARS.
    registry_ci_password: test-render-only-not-a-secret
    registry_oidc_client_secret: test-render-only-not-a-secret
  tasks:
    - ansible.builtin.template:
        src: "{{ repo }}/ansible/roles/registry_zot/templates/config.json.j2"
        dest: "{{ out }}"
        mode: "0600"
YML
ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=0 ANSIBLE_INVENTORY_UNPARSED_WARNING=0 \
  "$ABIN/ansible-playbook" -i localhost, "$WORK/render.yml" -e "repo=$REPO_ROOT" -e "out=$WORK/ansible.json" >"$WORK/play.log" 2>&1 \
  || { cat "$WORK/play.log" >&2; echo "FAIL: the template did not render under ansible-core $ANSIBLE_CORE" >&2; exit 1; }

"$VPY" - "$REPO_ROOT" "$WORK/ansible.json" <<'PYX'
import importlib.util, json, sys
root, rendered = sys.argv[1:3]
spec = importlib.util.spec_from_file_location("t", f"{root}/scripts/tests/test_registry_zot_retention.py")
t = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t)
plain = json.loads(t._render_config())
ansible = json.load(open(rendered, encoding="utf-8"))
if plain != ansible:
    def walk(a, b, path=""):
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(set(a) | set(b)):
                walk(a.get(k), b.get(k), f"{path}.{k}" if path else k)
        elif a != b:
            print(f"DIFF {path}: jinja2={json.dumps(a)[:200]} ansible={json.dumps(b)[:200]}", file=sys.stderr)
    walk(plain, ansible)
    sys.exit("FAIL: the Ansible render differs from the plain-jinja2 render the unit tests check")
acl = ansible["http"]["accessControl"]["repositories"]
ci = {k: next(g["actions"] for g in v["policies"] if g.get("users") == ["ci"]) for k, v in acl.items()}
assert ci["**"] == ["read", "create", "update", "delete"], ci["**"]
for k, actions in ci.items():
    want_delete = not any(k == p + "/**" or k.startswith(p + "/") for p in ("relay", "workbricks"))
    assert ("delete" in actions) == want_delete, (k, actions)
print(f"ansible render == jinja2 render ({len(acl)} accessControl entries; ci keeps delete outside relay/** and workbricks/**)")
PYX

# The same comparison with scoped users whose exact entries sit under another user's `<prefix>/**`: the
# template's cover loop (zot's longest-match rule) renders nothing for today's defaults, so render it here.
"$VPY" - "$REPO_ROOT" "$WORK/cover-vars.json" <<'PYX'
import importlib.util, json, sys
root, out = sys.argv[1:3]
spec = importlib.util.spec_from_file_location("t", f"{root}/scripts/tests/test_registry_zot_retention.py")
t = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t)
users = t._load_defaults()["registry_zot_scoped_push_users"] + [
    {"user": "x-ci", "repositories": "x/**"},
    {"user": "x-signer", "repositories": ["x/abc", "x/b/cde"]},
    {"user": "x-two", "repositories": ["x/b/**", "y/**"]},
]
json.dump({"registry_zot_scoped_push_users": users}, open(out, "w", encoding="utf-8"))
PYX
ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=0 ANSIBLE_INVENTORY_UNPARSED_WARNING=0 \
  "$ABIN/ansible-playbook" -i localhost, "$WORK/render.yml" -e "repo=$REPO_ROOT" -e "out=$WORK/cover.json" \
  -e "@$WORK/cover-vars.json" >"$WORK/play-cover.log" 2>&1 \
  || { cat "$WORK/play-cover.log" >&2; echo "FAIL: the cover render failed under ansible-core $ANSIBLE_CORE" >&2; exit 1; }
"$VPY" - "$REPO_ROOT" "$WORK/cover-vars.json" "$WORK/cover.json" <<'PYX'
import importlib.util, json, sys
root, varsf, rendered = sys.argv[1:4]
spec = importlib.util.spec_from_file_location("t", f"{root}/scripts/tests/test_registry_zot_retention.py")
t = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t)
plain = json.loads(t._render_config(json.load(open(varsf, encoding="utf-8"))))
ansible = json.load(open(rendered, encoding="utf-8"))
if plain != ansible:
    sys.exit("FAIL: the Ansible cover render differs from the plain-jinja2 render")
acl = ansible["http"]["accessControl"]
assert t._effective_actions(acl, "x/abc", "x-ci") == {"read", "create", "update"}, acl["repositories"].get("x/abc")
assert t._effective_actions(acl, "x/b/cde", "x-two") == {"read", "create", "update"}
print("ansible cover render == jinja2 render (a covering user keeps its grant on an exact entry)")
PYX
echo "test-registry-zot-ansible-render: OK (ansible-core $ANSIBLE_CORE)"
