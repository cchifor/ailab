#!/usr/bin/env python3
"""Render the dev_worker role under the real ansible-core, offline, and dump what a converge would ask for.

For every task the play compiles (every file tasks/main.yml imports, the openbao_agent role openbao.yml
imports, and the handlers): its name, module arguments and environment rendered with that task's
variables, once per loop item, plus its other keywords as written; for every template task, the file the
template module would write, rendered the way that module does; and every dev_worker_* variable,
resolved. Nothing runs and nothing is contacted: a value that cannot be rendered offline (a registered
result, an unset fact) is kept as its source text, so the same gap on both sides compares equal.

This is the evidence for a refactor that must not change what the live workers get: dump the base and
the change with the same variable files, then diff the two (test-tool-manifest.sh does it when
BASE_ROLES is set). A deliberate bump shows up in that diff as exactly the values it changes.

Usage: python3 render-role.py ROLES_DIR OUT.json [--host dev-worker-3] [VARS.yml ...]
  ROLES_DIR  a roles directory holding dev_worker and openbao_agent
  VARS.yml   files of variables layered over the role defaults in the order given (for example
             group_vars/dev_workers.yml, then host_vars/<host>.yml); they are applied as extra vars
Needs ansible-core (CI: ansible==14.0.0) and PyYAML. Never prints a variable's value.
"""
import argparse
import json
import os
import sys

FACTS = {
    "architecture": "x86_64",
    "distribution": "Ubuntu",
    "distribution_release": "noble",
    "distribution_version": "24.04",
    "os_family": "Debian",
    "hostname": None,  # the host name, set below
    "default_ipv4": {"address": "192.168.0.10", "interface": "eth0"},
}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("roles_dir")
    ap.add_argument("out")
    ap.add_argument("vars_files", nargs="*")
    ap.add_argument("--host", default="dev-worker-3")
    # Intermixed: the suite passes --host between OUT and the VARS files, which plain parse_args refuses.
    a = ap.parse_intermixed_args()
    roles_dir = os.path.abspath(a.roles_dir)
    # Before ansible is imported: its configuration is read once, at import.
    os.environ["ANSIBLE_ROLES_PATH"] = roles_dir
    os.environ["ANSIBLE_NOCOLOR"] = "1"
    os.environ["ANSIBLE_DEPRECATION_WARNINGS"] = "0"
    os.environ["ANSIBLE_LOCALHOST_WARNING"] = "0"

    import yaml
    from ansible import context
    from ansible.inventory.manager import InventoryManager
    from ansible.module_utils.common.collections import ImmutableDict
    from ansible.parsing.dataloader import DataLoader
    from ansible.playbook.block import Block
    from ansible.playbook.play import Play
    from ansible.plugins.loader import init_plugin_loader
    from ansible.template import Templar, trust_as_template
    from ansible.vars.manager import VariableManager

    init_plugin_loader([])
    context.CLIARGS = ImmutableDict(tags=["all"], skip_tags=[], check=False, diff=False, verbosity=0,
                                    connection="local", forks=1, become=False)
    loader = DataLoader()
    loader.set_basedir(roles_dir)
    inv = InventoryManager(loader=loader, sources=[a.host + ","])
    vm = VariableManager(loader=loader, inventory=inv)
    facts = dict(FACTS, hostname=a.host)
    extra = {"ansible_facts": facts, "dev_worker_users": [{"name": "c4", "home": "/home/c4"}]}
    extra.update({"ansible_" + k: v for k, v in facts.items()})
    for path in a.vars_files:
        with open(path, encoding="utf-8") as f:
            extra.update(yaml.safe_load(f) or {})
    vm._extra_vars = extra
    host = inv.get_host(a.host)
    play = Play().load({"name": "render", "hosts": a.host, "gather_facts": False, "become": True,
                        "roles": ["dev_worker"]}, variable_manager=vm, loader=loader)

    def plain(value):
        """JSON-safe, with Ansible's tagged types reduced to plain ones, and the roles directory (which
        differs between the two trees compared: role_path, playbook_dir) written as <roles>."""
        return json.loads(json.dumps(value, default=str, sort_keys=True).replace(roles_dir, "<roles>"))

    def task_vars(task):
        v = vm.get_vars(play=play, host=host, task=task, include_hostvars=False)
        # What the task executor adds (executor/task_executor.py): lookups and templates search here.
        v["ansible_search_path"] = task.get_search_path() + [loader.get_basedir()]
        return v

    def render(templar, value):
        try:
            return {"ok": plain(templar.template(value))}
        except Exception:  # noqa: BLE001 -- any render failure is recorded, never raised
            return {"source": plain(value)}

    def where(task):
        path = task.get_path() or ""
        role = task._role.get_name() if task._role else ""
        return role, os.path.basename(path.rsplit(":", 2)[0]) if path else ""

    seen = {}
    tasks_out = []

    def walk(items, kind):
        for item in items:
            if isinstance(item, Block):
                walk(item.block, kind)
                walk(item.rescue, kind)
                walk(item.always, kind)
                continue
            task = item
            if task.action in ("meta",) and not task.name:
                continue
            role, file = where(task)
            key = "%s/%s:%s" % (role, file, task.name)
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > 1:
                key += "#%d" % seen[key]
            v = task_vars(task)
            t = Templar(loader=loader, variables=v)
            entry = {"key": key, "kind": kind, "action": task.action,
                     "keywords": plain({k: getattr(task, k, None) for k in (
                         "when", "tags", "become", "become_user", "notify", "register", "changed_when",
                         "failed_when", "check_mode", "no_log", "delegate_to", "run_once")
                         if getattr(task, k, None) not in (None, [], "")})}
            entry["keywords"]["vars"] = plain(task.vars) if task.vars else {}
            entry["keywords"]["loop_control"] = plain(task.loop_control.loop_var) if task.loop_control else None
            entry["name"] = render(t, task.name)
            items_out = []
            loop_items = [None]
            if task.loop is not None:
                looped = render(t, task.loop)
                entry["loop"] = looped
                loop_items = looped.get("ok") if isinstance(looped.get("ok"), list) else None
            if loop_items is None:  # an unrenderable loop: the task's source, once
                items_out.append({"args": {"source": plain(task.args)},
                                  "environment": {"source": plain(task.environment)}})
            for it in loop_items or []:
                iv = dict(v)
                if task.loop is not None:
                    iv[(task.loop_control.loop_var if task.loop_control else None) or "item"] = it
                it_t = Templar(loader=loader, variables=iv)
                one = {"args": render(it_t, task.args), "environment": render(it_t, task.environment)}
                if task.action in ("ansible.builtin.template", "template") and "ok" in one["args"]:
                    one["template"] = render_template(it_t, task, one["args"]["ok"], iv)
                items_out.append(one)
            entry["items"] = items_out
            tasks_out.append(entry)

    def render_template(templar, task, args, iv):
        """What the template module writes (plugins/action/template.py): trim_blocks on, no backslash escaping."""
        src = args.get("src")
        for base in iv["ansible_search_path"]:
            path = os.path.join(base, "templates", src)
            if os.path.isfile(path):
                break
        else:
            return {"missing": src}
        with open(path, encoding="utf-8") as f:
            text = f.read()
        tv = dict(iv)
        try:
            data_templar = templar.copy_with_new_env(searchpath=[os.path.dirname(path)], available_variables=tv)
            out = data_templar.template(trust_as_template(text), escape_backslashes=False, overrides={
                "trim_blocks": args.get("trim_blocks", True), "lstrip_blocks": args.get("lstrip_blocks", False),
                "newline_sequence": args.get("newline_sequence", "\n")})
            return {"ok": out if isinstance(out, str) else plain(out)}
        except Exception:  # noqa: BLE001
            return {"source": text}

    blocks = play.compile()
    walk(blocks, "task")
    for block in play.compile_roles_handlers():
        walk([block], "handler")

    # Every dev_worker_* variable as the role's own tasks see it.
    probe = next(t for b in blocks for t in b.block if not isinstance(t, Block) and t._role
                 and t._role.get_name() == "dev_worker")
    v = task_vars(probe)
    t = Templar(loader=loader, variables=v)
    variables = {k: render(t, v[k]) for k in sorted(v) if k.startswith("dev_worker_")}

    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"host": a.host, "vars_files": [os.path.basename(p) for p in a.vars_files],
                   "variables": variables, "tasks": tasks_out}, f, indent=1, sort_keys=True)
        f.write("\n")
    rendered = sum(1 for e in tasks_out for i in e["items"] if "ok" in i["args"])
    print("render-role: %d tasks, %d task renders, %d variables -> %s" % (
        len(tasks_out), rendered, len(variables), os.path.basename(a.out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
