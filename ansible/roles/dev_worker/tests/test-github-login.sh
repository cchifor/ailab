#!/usr/bin/env bash
# The per-host GitHub login (dev_worker_github_token_from_openbao): the owner's GitHub token, rendered by the bao
# agent as each user's ~/.config/gh/hosts.yml, and git's github.com helper pointed at gh. Plain bash driving one
# python3 program, in the style of test-gitea-identity.sh: the role's own templates and task scripts, cut out of
# the shipped files and run against fixtures. No vault, no network, no gh.
#   [A] the render chain: github-hosts.ctmpl.j2 through Jinja (as the template module renders it) and then the
#       agent's KV substitution (toJSON as consul-template does it) gives gh's multi-account hosts.yml, marker
#       first, and any value stays one YAML scalar;
#   [B] agent.hcl: no GitHub stanza unless the probe's fact is true; then one per user, 0600, chowned, fail-closed;
#   [C] the probe (tasks/openbao.yml) against a stub cred: present, absent, vault gone, a value that is not
#       token-shaped, and never the value in its output;
#   [D] git's github.com pair (tasks/github_credential.yml) with real git: written, idempotent, repaired, refused
#       when set by hand or with no gh, and in use: github.com asks gh and not the read-only store, git.chifor.me
#       still the store; only where the login is rendered;
#   [E] the removal where no login is rendered: with the switch's record every hosts.yml and then the record,
#       without it only a file the agent rendered (its marker on line 1);
#   [F] wiring: off by default, on only in host_vars/dev-worker-6.yml, the login name assert, the order of the
#       tasks around the switch, the managed-file list, the record, the drift test, the health check.
# CI: .gitea/workflows/dev-worker-scripts.yaml. Linux only. Needs python3 with jinja2 and PyYAML, and git; a
# missing one FAILS the suite, it never skips.
#
# Usage: bash ansible/roles/dev_worker/tests/test-github-login.sh   (exit 0 = pass)
set -uo pipefail
ROLE="$(cd "$(dirname "$0")/.." && pwd)"
command -v python3 >/dev/null 2>&1 || { echo "FATAL: python3 not found"; exit 2; }
command -v git >/dev/null 2>&1 || { echo "FATAL: git not found"; exit 2; }
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cd "$WORK" || exit 2 # never inside a repository: git below must not discover one

python3 - "$ROLE" "$WORK" <<'PY'
import json, os, pwd, re, shlex, subprocess, sys

try:
    import jinja2, yaml
except ImportError as e:
    raise SystemExit("FATAL: %s (needs jinja2 and PyYAML)" % e)

ROLE, WORK = sys.argv[1], sys.argv[2]
ANSIBLE = os.path.dirname(os.path.dirname(ROLE))
fails = 0


def check(ok, label, detail=None):
    global fails
    print("  %s: %s" % ("PASS" if ok else "FAIL", label))
    if not ok:
        fails += 1
        if detail is not None:
            print("    %s" % (detail,))


def read(rel):
    with open(os.path.join(ROLE, rel), encoding="utf-8") as f:
        return f.read()


def tasks_in(rel):
    return yaml.safe_load(read(rel)) or []


def task(rel, prefix):
    hits = [t for t in tasks_in(rel) if str(t.get("name", "")).startswith(prefix)]
    if len(hits) != 1:
        raise SystemExit("FATAL: %s has %d tasks named %r" % (rel, len(hits), prefix))
    return hits[0]


def position(rel, prefix):
    names = [str(t.get("name", "")) for t in tasks_in(rel)]
    return next((i for i, n in enumerate(names) if n.startswith(prefix)), -1)


def to_bool(v):
    return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")


# What the template module does (trim_blocks on, the trailing newline kept), with ansible's filters and tests
# that these files use.
ENV = jinja2.Environment(trim_blocks=True, keep_trailing_newline=True)
ENV.filters["bool"] = to_bool
ENV.filters["quote"] = lambda s: shlex.quote(str(s))
ENV.tests["match"] = lambda v, pat: re.match(pat, str(v)) is not None


def render(text, **v):
    return ENV.from_string(text).render(**v)


DEFAULTS = yaml.safe_load(read("defaults/main.yml"))
VARS = yaml.safe_load(read("vars/main.yml"))
MARKER = VARS["dev_worker_github_hosts_marker"]
TOKEN = "ghp_" + "Ab3" * 12  # synthetic, token-shaped
HOST = "dev-worker-6"

print("[A] the render chain gives gh's multi-account hosts.yml")
CTMPL = read("templates/github-hosts.ctmpl.j2")


def go_to_json(value):
    """consul-template's toJSON on a string: Go's json.Marshal, which also escapes <, > and &."""
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


FIELD = r"\{\{ \.Data\.data\.([a-z_]+)((?: \| toJSON)?) \}\}"


def agent_render(ctmpl_out, host, fields):
    """The bao agent's pass: one `with secret` block over this slot's KV-v2 path, field access, toJSON."""
    lines = ctmpl_out.split("\n", 1)
    m = re.fullmatch(r'\{\{ with secret "af/data/dev-workers/([^"]+)" \}\}(.*)\{\{ end \}\}', lines[1], re.S)
    if not m:
        raise SystemExit("FATAL: not the marker line then a single `with secret` block: %r" % ctmpl_out)
    used = re.findall(FIELD, m.group(2))
    body = re.sub(FIELD, lambda f: go_to_json(fields[f.group(1)]) if f.group(2) else fields[f.group(1)], m.group(2))
    return lines[0], m.group(1), used, body


for user in ("cchifor", "a-b"):
    out = render(CTMPL, inventory_hostname=HOST, dev_worker_github_user=user, dev_worker_github_hosts_marker=MARKER)
    first, path, used, body = agent_render(out, HOST, {"github_token": TOKEN})
    check(first == MARKER, "A1: the first line is the marker (%s)" % user, first)
    check(path == HOST and used == [("github_token", " | toJSON")] * 2,
          "A2: it reads github_token from this slot's own document only, both times through toJSON", (path, used))
    check("{{" not in body and "{%" not in body, "A3: no template markup is left after both passes", body)
    doc = yaml.safe_load(first + "\n" + body)
    want = {"github.com": {"git_protocol": "https", "users": {user: {"oauth_token": TOKEN}},
                           "oauth_token": TOKEN, "user": user}}
    check(doc == want, "A4: gh's layout, the token under users.%s and for the active account" % user, doc)
    check(body.endswith("user: %s\n" % user), "A5: the file ends with one newline")
# The agent re-renders on a changed KV value with no converge, so no probe: whatever the value, it stays one
# scalar, and the rest of the file is unchanged.
for hostile in ("ghp_x: y # z", "ghp_x\nuser: someone-else", 'q"uote\\back', "<&>\ttab", "'single'", "- [a, {b: c}]"):
    first, path, used, body = agent_render(render(CTMPL, inventory_hostname=HOST, dev_worker_github_user="cchifor",
                                                  dev_worker_github_hosts_marker=MARKER), HOST, {"github_token": hostile})
    try:
        doc = yaml.safe_load(first + "\n" + body)
    except yaml.YAMLError as e:
        doc = e
    want = {"github.com": {"git_protocol": "https", "users": {"cchifor": {"oauth_token": hostile}},
                           "oauth_token": hostile, "user": "cchifor"}}
    check(doc == want, "A6: a value of %r stays one scalar" % hostile, doc)

print("[B] agent.hcl renders the stanza only when the probe's fact is true")
HCL = read("templates/openbao-agent.hcl.j2")
USERS = [{"name": "c4", "home": "/home/c4"}, {"name": "agent", "home": "/home/agent"}]


def hcl(present):
    return render(HCL, dev_worker_users=USERS, dev_worker_openbao_addr="https://openbao.example:30820",
                  dev_worker_codex_host_owned_login=True, dev_worker_github_token_present=present,
                  dev_worker_github_user="cchifor", inventory_hostname=HOST)


check("github" not in hcl(False).lower(), "B1: fact false: no GitHub stanza at all")
on = hcl(True)
stanzas = [s for s in re.findall(r"template \{\n(.*?)\n\}", on, re.S) if "github-hosts.ctmpl" in s]
check(len(stanzas) == len(USERS), "B2: one stanza per user", len(stanzas))
for user, s in zip(USERS, stanzas):
    dest = user["home"] + "/.config/gh/hosts.yml"
    kv = dict(re.findall(r'^\s*(\w+)\s*=\s*(.*?)\s*$', s, re.M))
    check(kv.get("source") == '"/etc/openbao-agent/github-hosts.ctmpl"' and kv.get("destination") == '"%s"' % dest
          and kv.get("perms") == '"0600"' and kv.get("command") == '"chown -h %s:%s %s"' % (user["name"], user["name"], dest)
          and kv.get("error_on_missing_key") == "true",
          "B3: %s: hosts.yml from the template, 0600, chowned to the user (not through a symlink), fail-closed"
          % user["name"], kv)

print("[C] the probe, against a stub cred and hostname")
probe_task = task("tasks/openbao.yml", "Probe this host's github_token KV field")
stubs, fix = os.path.join(WORK, "stubs"), os.path.join(WORK, "kv")
os.makedirs(stubs)
os.makedirs(os.path.join(fix, HOST))
CRED = os.path.join(stubs, "cred")
with open(CRED, "w") as f:  # `cred get <name> <field>` from $FIX/<name>/<field>; `cred list` exits $LIST_RC
    f.write('#!/bin/sh\nif [ "$1" = list ]; then exit "${LIST_RC:-0}"; fi\n[ "$1" = get ] || exit 2\n'
            '[ -f "$FIX/$2/$3" ] || { echo "cred: no field $3" >&2; exit 1; }\ncat "$FIX/$2/$3"\n')
with open(os.path.join(stubs, "hostname"), "w") as f:
    f.write("#!/bin/sh\necho %s\n" % HOST)
for s in ("cred", "hostname"):
    os.chmod(os.path.join(stubs, s), 0o755)
probe_sh = render(probe_task["ansible.builtin.shell"])
check(probe_sh.count("/usr/local/bin/cred") == 2, "C0: the probe calls the installed cred helper (get, then list)")
probe_sh = probe_sh.replace("/usr/local/bin/cred", CRED)
field = os.path.join(fix, HOST, "github_token")


def probe(value, list_rc=0):
    if value is None:
        if os.path.exists(field):
            os.remove(field)
    else:
        with open(field, "w") as f:
            f.write(value)
    env = dict(os.environ, PATH=stubs + ":" + os.environ["PATH"], FIX=fix, LIST_RC=str(list_rc))
    return subprocess.run(["bash", "-c", probe_sh], env=env, capture_output=True, text=True)


r = probe(TOKEN)
check(r.returncode == 0 and r.stdout == "present\n", "C1: a token-shaped field: rc 0, 'present'", (r.returncode, r.stdout))
check(TOKEN not in r.stdout + r.stderr, "C2: ...and the value is not in its output")
r = probe(None)
check(r.returncode == 90 and r.stdout.strip() == "missing:github_token", "C3: no field, vault answering: rc 90",
      (r.returncode, r.stdout))
r = probe(None, list_rc=1)
check(r.returncode == 91, "C4: no field and the vault gone: rc 91 (an outage is not 'absent')", r.returncode)
for bad_value in ("", "ghp_abc:def", "ghp_abc def", "ghp_abc\nuser: someone-else", "ghp_abc'x", "ghp_abc#x"):
    r = probe(bad_value)
    check(r.returncode == 92 and (not bad_value or bad_value not in r.stdout + r.stderr),
          "C5: %r is refused (rc 92), and not printed" % bad_value, (r.returncode, r.stdout, r.stderr))
check(probe_task.get("failed_when") == "dev_worker_github_probe.rc not in [0, 90]" and probe_task.get("check_mode") is False,
      "C6: only present and absent pass; it runs under --check too", (probe_task.get("failed_when"), probe_task.get("check_mode")))
when = [str(w) for w in probe_task.get("when", [])]
check("dev_worker_github_token_from_openbao | bool" in when and any("deferred" in w for w in when),
      "C7: probed only where the login is on, and not on a host whose agent has never been verified", when)
fact_task = task("tasks/openbao.yml", "Record whether the agent renders this host's GitHub login")["ansible.builtin.set_fact"]
check("cacheable" not in fact_task, "C8: the fact is re-derived every run (not cacheable)")
fact = fact_task["dev_worker_github_token_present"]
for toggle, rc, want in ((True, 0, "True"), (True, 90, "False"), (False, 0, "False")):
    got = render(fact, dev_worker_github_token_from_openbao=toggle, dev_worker_github_probe={"rc": rc}).strip()
    check(got == want, "C9: login %s, probe rc %d: renders=%s" % ("on" if toggle else "off", rc, want), got)
got = render(fact, dev_worker_github_token_from_openbao=True, dev_worker_github_probe={"skipped": True}).strip()
check(got == "False", "C9: a skipped probe (deferred) renders nothing", got)

print("[D] git's github.com pair, with real git")
helper_task = task("tasks/github_credential.yml", "Point git at gh for https://github.com")
home = os.path.join(WORK, "home")
os.makedirs(os.path.join(home, ".config"))
GITENV = {k: v for k, v in os.environ.items()
          if not k.startswith("GIT_") and k not in ("SSH_ASKPASS",)}
GITENV.update(HOME=home, XDG_CONFIG_HOME=os.path.join(home, ".config"), GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
CFG = os.path.join(home, ".gitconfig")
KEY = "credential.https://github.com.helper"
# A stub gh where the task expects it (git runs an absolute-path helper directly).
bindir = os.path.join(WORK, "bin")
os.makedirs(bindir)
gh = os.path.join(bindir, "gh")
with open(gh, "w") as f:
    f.write('#!/bin/sh\n[ "$1 $2" = "auth git-credential" ] || exit 2\ncat >/dev/null\n'
            '[ "$3" = get ] && printf "protocol=https\\nhost=github.com\\nusername=cchifor\\npassword=stub-gh-token\\n"\nexit 0\n')
os.chmod(gh, 0o755)
WANT = "!%s auth git-credential" % gh
check(VARS.get("dev_worker_github_gh_bin") == "/usr/bin/gh", "D0: gh is the cli.github.com package's /usr/bin/gh",
      VARS.get("dev_worker_github_gh_bin"))


def git(*args, stdin=None):
    return subprocess.run(["git", *args], env=GITENV, capture_output=True, text=True, input=stdin, cwd=WORK)


def pair():
    return git("config", "--file", CFG, "--get-all", KEY).stdout


helper_sh = render(helper_task["ansible.builtin.shell"], item={"name": "c4", "home": home}, dev_worker_github_gh_bin=gh)


def migrate(script=helper_sh):
    return subprocess.run(["sh", "-c", script], env=GITENV, capture_output=True, text=True, cwd=WORK)


def reset(*values):
    git("config", "--file", CFG, "--unset-all", KEY)
    for v in values:
        git("config", "--file", CFG, "--add", KEY, v)


r = migrate()  # no ~/.gitconfig at all
check(r.returncode == 0 and r.stdout.strip() == "changed" and pair() == "\n%s\n" % WANT,
      "D1: absent: the empty reset then gh, reported changed", (r.returncode, r.stdout, r.stderr, pair()))
git("config", "--file", CFG, "credential.helper", "/usr/local/bin/git-credential-store-readonly")
git("config", "--file", CFG, "credential.https://git.chifor.me.username", "dev-worker-6-bot")
r = migrate()
check(r.returncode == 0 and r.stdout == "", "D2: a re-run changes nothing", (r.returncode, r.stdout, r.stderr))
for label, values in (("gh without its reset", [WANT]), ("a lone empty reset", [""]),
                      ("a trailing empty entry after gh", ["", WANT, ""]), ("gh twice", ["", WANT, WANT])):
    reset(*values)
    r = migrate()
    check(r.returncode == 0 and r.stdout.strip() == "changed" and pair() == "\n%s\n" % WANT,
          "D3: %s is rewritten to the pair" % label, (r.returncode, r.stdout, r.stderr, pair()))
for label, values in (("a hand-set helper", ["", "!/opt/gh/bin/gh auth git-credential"]), ("store", ["store"])):
    reset(*values)
    r = migrate()
    check(r.returncode != 0 and r.stdout == "" and "unexpected" in r.stderr and pair() == "".join(v + "\n" for v in values),
          "D4: %s stops the task and is left as it was" % label, (r.returncode, r.stdout, r.stderr, pair()))
reset("", WANT)
with open(CFG) as f:
    good_cfg = f.read()
with open(CFG, "a") as f:
    f.write("[credential\n")
r = migrate()
check(r.returncode != 0 and r.stdout == "" and "cannot read" in r.stderr, "D5: an unreadable ~/.gitconfig stops the task",
      (r.returncode, r.stdout, r.stderr))
with open(CFG, "w") as f:
    f.write(good_cfg)
check(git("config", "--file", CFG, "--get-all", "credential.helper").stdout == "/usr/local/bin/git-credential-store-readonly\n"
      and git("config", "--file", CFG, "credential.https://git.chifor.me.username").stdout == "dev-worker-6-bot\n",
      "D6: the global read-only helper and the git.chifor.me username pin are untouched")

# No gh where the task expects it: nothing is written, since after the reset github.com would have no helper.
reset()
r = migrate(render(helper_task["ansible.builtin.shell"], item={"name": "c4", "home": home},
                   dev_worker_github_gh_bin=os.path.join(bindir, "no-gh")))
check(r.returncode != 0 and r.stdout == "" and "not installed" in r.stderr and pair() == "",
      "D11: with no gh installed the task stops and writes nothing", (r.returncode, r.stdout, r.stderr, pair()))

# In use: the pair with the stub gh, the role's read-only store as the global helper, and a ~/.git-credentials
# holding a github.com line too, which the reset must keep git from using.
store = os.path.join(bindir, "git-credential-store-readonly")
with open(store, "w") as f:
    f.write(read("files/git-credential-store-readonly"))
os.chmod(store, 0o755)
os.remove(CFG)
git("config", "--file", CFG, "credential.helper", store)
git("config", "--file", CFG, "credential.https://git.chifor.me.username", "dev-worker-6-bot")
r = migrate()
check(r.returncode == 0 and r.stdout.strip() == "changed", "D7: the pair goes in next to the read-only helper", (r.returncode, r.stderr))
with open(os.path.join(home, ".git-credentials"), "w") as f:
    f.write("https://dev-worker-6-bot:tok_gitea@git.chifor.me\nhttps://someone:tok_store@github.com\n")


def fill(hostname):
    return git("credential", "fill", stdin="protocol=https\nhost=%s\n\n" % hostname).stdout


out = fill("github.com")
check("password=stub-gh-token" in out.splitlines() and "tok_store" not in out,
      "D8: github.com asks gh, and not the read-only store (the reset)", out)
out = fill("git.chifor.me")
check("username=dev-worker-6-bot" in out.splitlines() and "password=tok_gitea" in out.splitlines(),
      "D9: git.chifor.me still gets the read-only store's line", out)
check(helper_task.get("when") == "dev_worker_github_token_present | default(false) | bool",
      "D10: the pair is written only where the agent renders the login this run (not on, field absent)",
      helper_task.get("when"))

print("[E] the removal where no login is rendered: the switch's record, else only a file the agent rendered")
find_task = task("tasks/github_credential.yml", "Find GitHub logins the agent rendered")
remove_task = task("tasks/github_credential.yml", "Remove the GitHub logins the agent rendered")
STAMP = "/etc/openbao-agent/github-hosts.rendered"
stamp = os.path.join(WORK, "github-hosts.rendered")
homes = {u: os.path.join(WORK, "homes", u) for u in ("rendered", "byhand", "none", "later")}
for h in homes.values():
    os.makedirs(os.path.join(h, ".config", "gh"))
rendered = render(CTMPL, inventory_hostname=HOST, dev_worker_github_user="cchifor", dev_worker_github_hosts_marker=MARKER)
with open(os.path.join(homes["rendered"], ".config/gh/hosts.yml"), "w") as f:
    f.write(rendered)  # what the agent writes starts with the same line
with open(os.path.join(homes["byhand"], ".config/gh/hosts.yml"), "w") as f:
    f.write("github.com:\n    user: someone\n    oauth_token: tok_hand\n")
with open(os.path.join(homes["later"], ".config/gh/hosts.yml"), "w") as f:
    f.write("github.com:\n" + MARKER + "\n")
find_sh = render(find_task["ansible.builtin.shell"], dev_worker_github_hosts_marker=MARKER,
                 dev_worker_users=[{"name": u, "home": h} for u, h in homes.items()])
check(find_sh.count(STAMP) == 1, "E0: the search reads the record the switch writes", STAMP)
find_sh = find_sh.replace(STAMP, stamp)
r = subprocess.run(["bash", "-c", find_sh], capture_output=True, text=True)
check(r.returncode == 0 and r.stdout.splitlines() == [os.path.join(homes["rendered"], ".config/gh/hosts.yml")],
      "E1: no record: only the rendered file is listed (not a hand login, not a missing file, not a marker below line 1)",
      (r.returncode, r.stdout, r.stderr))
check("tok_hand" not in r.stdout + r.stderr, "E2: no token is read out")
with open(stamp, "w") as f:
    f.write(MARKER + "\n")
r = subprocess.run(["bash", "-c", find_sh], capture_output=True, text=True)
want_all = [os.path.join(homes[u], ".config/gh/hosts.yml") for u in ("rendered", "byhand", "later")] + [stamp]
check(r.returncode == 0 and r.stdout.splitlines() == want_all,
      "E4: with the record: every user's hosts.yml, whatever gh made of it, and the record LAST",
      (r.returncode, r.stdout, r.stderr))
os.remove(stamp)
off = "not (dev_worker_github_token_present | default(false) | bool)"
check(find_task.get("when") == off and remove_task.get("when") == off and find_task.get("check_mode") is False
      and "dev_worker_github_rendered_logins.stdout_lines" in str(remove_task.get("loop"))
      and remove_task["ansible.builtin.file"].get("state") == "absent",
      "E3: both run only where no login is rendered this run, and remove exactly what the read-only search listed, in order")

print("[F] wiring")
check(DEFAULTS.get("dev_worker_github_token_from_openbao") is False and DEFAULTS.get("dev_worker_github_user") == "cchifor",
      "F1: off by default; the account is cchifor")
on_hosts, seen = [], []
for sub in ("host_vars", "group_vars"):
    for root, _, files in os.walk(os.path.join(ANSIBLE, sub)):
        for name in sorted(files):
            if not name.endswith((".yml", ".yaml")):
                continue
            path = os.path.join(root, name)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            if "dev_worker_github_token_from_openbao" not in text:
                continue
            seen.append(os.path.relpath(path, ANSIBLE))
            data = yaml.safe_load(text) or {}
            if to_bool(data.get("dev_worker_github_token_from_openbao", False)):
                on_hosts.append(os.path.relpath(path, ANSIBLE))
check(on_hosts == [os.path.join("host_vars", "dev-worker-6.yml")], "F2: on in host_vars/dev-worker-6.yml and nowhere else",
      (on_hosts, seen))
gh_assert = task("tasks/main.yml", "Assert the GitHub login name")
check("always" in gh_assert.get("tags", []) and position("tasks/main.yml", "Assert the GitHub login name")
      < position("tasks/main.yml", "OpenBao credential plumbing"), "F3: the login assert runs on every tag, before openbao.yml")


def login_ok(name):
    return all(render("{{ %s }}" % c, dev_worker_github_user=name) == "True" for c in gh_assert["ansible.builtin.assert"]["that"])


for name in ("cchifor", "a", "a-b", "A1-b2-c3", "x" * 39):
    check(login_ok(name), "F4: %r passes" % name)
for name in ("", "-a", "a-", "a--b", "x" * 40, "cchifor\n", "a b", "a:b", "a_b", "a/b", 12345):
    check(not login_ok(name), "F5: %r is refused" % (name,))
OB = "tasks/openbao.yml"
switch_at = position(OB, "Switch the agent onto")
check(-1 < position(OB, "Probe this host's github_token") < position(OB, "Record whether the agent renders this host's GitHub")
      < switch_at and -1 < position(OB, "Ensure each user's ~/.config/gh exists") < switch_at
      and position(OB, "GitHub login for git, and its removal") > switch_at,
      "F6: probe, fact and directory before the switch; git's side and the removal after it")
gh_dir = task(OB, "Ensure each user's ~/.config/gh exists")
check(gh_dir["ansible.builtin.file"].get("mode") == "0700" and gh_dir["ansible.builtin.file"].get("owner") == "{{ item.name }}"
      and gh_dir.get("when") == "dev_worker_github_token_from_openbao | bool",
      "F7: ~/.config/gh is made user-owned 0700 where the login is on")
check(task(OB, "GitHub login for git, and its removal").get("ansible.builtin.import_tasks") == "github_credential.yml",
      "F8: openbao.yml imports github_credential.yml")
SW = "tasks/openbao_switch.yml"
switch = task(SW, "Switch the agent onto")
laid = next(t for t in switch["block"] if str(t.get("name", "")).startswith("Lay down the GitHub login render template"))
check(laid["ansible.builtin.template"].get("dest") == "/etc/openbao-agent/github-hosts.ctmpl" and not laid.get("when")
      and "github-hosts.ctmpl" in VARS["dev_worker_openbao_switch_files"],
      "F9: every host gets github-hosts.ctmpl, a managed file the rollback restores")
inside = [str(t.get("name", "")) for t in switch["block"]]
rec_at = next((i for i, n in enumerate(inside) if n.startswith("Record that the agent renders the GitHub login")), -1)
hcl_at = next((i for i, n in enumerate(inside) if n.startswith("Lay down the bao agent config")), -1)
rec = switch["block"][rec_at] if rec_at > -1 else {}
check(-1 < rec_at < hcl_at and rec.get("ansible.builtin.copy", {}).get("dest") == STAMP
      and rec.get("ansible.builtin.copy", {}).get("mode") == "0644"
      and rec.get("when") == "dev_worker_github_token_present | default(false) | bool",
      "F9c: the switch writes the record, only where it renders the login, before the agent.hcl that names it", rec)
restart_when = str(next(t for t in switch["block"] if str(t.get("name", "")).startswith("Restart openbao-agent onto")).get("when"))
check("(dev_worker_github_ctmpl is changed and dev_worker_github_token_present | default(false) | bool)" in restart_when
      and "dev_worker_render_ctmpls is changed" in restart_when,
      "F9b: a change to it restarts the agent only where agent.hcl renders the login", restart_when)
verify = next(t for t in switch["block"] if str(t.get("name", "")).startswith("Verify the agent restarted"))["ansible.builtin.shell"]
vf = render(verify, dev_worker_users=USERS, dev_worker_github_token_present=True, dev_worker_github_user="cchifor",
            dev_worker_codex_host_owned_login=True)
check(all("/.config/gh/hosts.yml" in vf and '"600 %s"' % u["name"] in vf for u in USERS) and "'[[:space:]]*user: cchifor'" in vf
      and "hosts.yml" not in render(verify, dev_worker_users=USERS, dev_worker_codex_host_owned_login=True),
      "F10: the health check requires each user's hosts.yml (0600, the user's, naming the account) only when rendered")
# The drift search, run: it must flag what the health check above would refuse, "absent" (the restart renders
# it) or "other" (removed first, then rendered from scratch), and leave a good file alone, in any indentation.
drift = next(t for t in switch["block"] if str(t.get("name", "")).startswith("Find credential files that are missing"))
me = pwd.getpwuid(os.getuid()).pw_name
cases = {"good": ("github.com:\n    user: cchifor\n", 0o600, None),
         "reindented": ("github.com:\n  user: cchifor\n", 0o600, None),
         "missing": (None, None, "absent"), "empty": ("", 0o600, "other"),
         "loose": ("github.com:\n    user: cchifor\n", 0o644, "other"),
         "foreign": ("github.com:\n    user: someone\n", 0o600, "other")}
dusers = []
for name, (text, mode, _) in cases.items():
    h = os.path.join(WORK, "drift", name)
    os.makedirs(os.path.join(h, ".config", "gh"))
    if text is not None:
        p = os.path.join(h, ".config/gh/hosts.yml")
        with open(p, "w") as f:
            f.write(text)
        os.chmod(p, mode)
    dusers.append({"name": me, "home": h})
dr = render(drift["ansible.builtin.shell"], dev_worker_users=dusers, dev_worker_github_token_present=True,
            dev_worker_github_user="cchifor", dev_worker_gitea_user="x")
r = subprocess.run(["bash", "-c", dr], capture_output=True, text=True)
got = sorted(l for l in r.stdout.splitlines() if "/.config/gh/" in l)
want = sorted("%s %s" % (v[2], os.path.join(WORK, "drift", k, ".config/gh/hosts.yml")) for k, v in cases.items() if v[2])
check(r.returncode == 0 and got == want, "F11: where it is rendered, a missing, empty, loose or foreign hosts.yml is drift",
      (r.returncode, got, r.stderr))
check("hosts.yml" not in render(drift["ansible.builtin.shell"], dev_worker_users=USERS, dev_worker_gitea_user="x"),
      "F11b: ...and where it is not, hosts.yml is not looked at")
rm_other = next(t for t in switch["block"] if str(t.get("name", "")).startswith("Remove the ones that name another login"))
check("'^other '" in str(rm_other.get("loop")), "F11c: an 'other' line is removed before the restart", rm_other.get("loop"))
guide = task(OB, "Publish the credential instructions")["ansible.builtin.blockinfile"]["block"]
check("dev_worker_github_token_present" in guide and "gh auth login" in guide,
      "F12: the agents are told about the login only where it is rendered")

print()
print("ALL PASS" if fails == 0 else "%d CHECK(S) FAILED" % fails)
sys.exit(1 if fails else 0)
PY
