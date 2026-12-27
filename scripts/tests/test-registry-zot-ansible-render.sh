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

# The role's render-time assert that every accessControl pattern is longer than its `<prefix>/**` cover, taken from
# tasks/main.yml by name so the play below runs the real task before it renders. The role must run it before too.
"$VPY" - "$REPO_ROOT" "$WORK/length-assert.yml" <<'PYX'
import sys, yaml
root, out = sys.argv[1:3]
tasks = yaml.safe_load(open(f"{root}/ansible/roles/registry_zot/tasks/main.yml", encoding="utf-8"))
names = [t.get("name") for t in tasks]
task = [t for t in tasks if t.get("name") == "Every accessControl pattern is longer than each `<prefix>/**` pattern covering it"]
assert len(task) == 1, "the length assert is missing from tasks/main.yml"
assert names.index(task[0]["name"]) < names.index("Apply the zot config (render, verify, reload in place or restart)"), \
    "the length assert runs after the zot config was applied"
yaml.safe_dump(task, open(out, "w", encoding="utf-8"))
PYX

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
    - ansible.builtin.include_tasks: "{{ work }}/length-assert.yml"
    - ansible.builtin.template:
        src: "{{ repo }}/ansible/roles/registry_zot/templates/config.json.j2"
        dest: "{{ out }}"
        mode: "0600"
YML
ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=0 ANSIBLE_INVENTORY_UNPARSED_WARNING=0 \
  "$ABIN/ansible-playbook" -i localhost, "$WORK/render.yml" -e "repo=$REPO_ROOT" -e "work=$WORK" -e "out=$WORK/ansible.json" >"$WORK/play.log" 2>&1 \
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
under = lambda k, p: k == p + "/**" or k.startswith(p + "/")
for k, actions in ci.items():
    want = (["read"] if under(k, "workbricks") else ["read", "create", "update"] if under(k, "relay")
            else ["read", "create", "update", "delete"])
    assert actions == want, (k, actions)
print(f"ansible render == jinja2 render ({len(acl)} accessControl entries; ci read-only under workbricks/**, no delete under relay/**)")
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
json.dump({"registry_zot_scoped_push_users": users,
           "registry_zot_ci_read_only_repositories": ["workbricks/**", "x/b/ro-entry"],
           "registry_zot_ci_no_delete_repositories": ["relay/**", "x/nd/**"]}, open(out, "w", encoding="utf-8"))
PYX
ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=0 ANSIBLE_INVENTORY_UNPARSED_WARNING=0 \
  "$ABIN/ansible-playbook" -i localhost, "$WORK/render.yml" -e "repo=$REPO_ROOT" -e "work=$WORK" -e "out=$WORK/cover.json" \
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
# ci rule entries no scoped user names: their own entries still repeat the covering users' grants.
assert t._effective_actions(acl, "x/b/ro-entry", "ci") == {"read"}
assert t._effective_actions(acl, "x/b/ro-entry", "x-two") == {"read", "create", "update"}
assert t._effective_actions(acl, "x/b/ro-entry", "x-ci") == {"read", "create", "update"}
assert t._effective_actions(acl, "x/nd/y", "ci") == {"read", "create", "update"}
assert t._effective_actions(acl, "x/nd/y", "x-ci") == {"read", "create", "update"}
print("ansible cover render == jinja2 render (a covering user keeps its grant on an exact entry)")
PYX

# The length assert must refuse a pattern no longer than its cover: `x/ab` (4) under `x/**` (4) is a tie, and the glob
# `x/*` (3) is shorter, so `x/**` hides it. The cover render above has longer globs under `x/**`, which must pass.
for short in 'x/ab' 'x/*'; do
"$VPY" - "$WORK/cover-vars.json" "$WORK/short-vars.json" "$short" <<'PYX'
import json, sys
v = json.load(open(sys.argv[1], encoding="utf-8"))
v["registry_zot_scoped_push_users"].append({"user": "x-short", "repositories": sys.argv[3]})
json.dump(v, open(sys.argv[2], "w", encoding="utf-8"))
PYX
if ANSIBLE_NOCOLOR=1 ANSIBLE_LOCALHOST_WARNING=0 ANSIBLE_INVENTORY_UNPARSED_WARNING=0 \
  "$ABIN/ansible-playbook" -i localhost, "$WORK/render.yml" -e "repo=$REPO_ROOT" -e "work=$WORK" -e "out=$WORK/short.json" \
  -e "@$WORK/short-vars.json" >"$WORK/play-short.log" 2>&1; then
  echo "FAIL: the length assert passed a pattern ($short) no longer than its cover (x/**)" >&2; exit 1
fi
grep -q "An accessControl pattern under x/\*\* is not longer than it" "$WORK/play-short.log" \
  || { cat "$WORK/play-short.log" >&2; echo "FAIL: the short-pattern play failed, but not on the length assert" >&2; exit 1; }
[ ! -e "$WORK/short.json" ] || { echo "FAIL: the template rendered despite the failed length assert" >&2; exit 1; }
echo "length assert refuses $short under x/** before the render"
done
echo "test-registry-zot-ansible-render: OK (ansible-core $ANSIBLE_CORE)"
