#!/usr/bin/env bash
# Behaviour of the OpenBao provision script of the Relay agent VM applier
# (kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml), against a STAND-IN `bao`. No vault, no
# network, no container:
#
#   bash scripts/tests/test-relay-agent-iac-provision.sh
#
# The stand-in keeps a vault as one JSON file and records every argv it is called with. It answers in the
# shapes the script parses (`bao read -field=...` prints `[a b]` for a list; `-format=json` is indented
# JSON), as the sibling tests measured them on a real 2.6.x server. It is a stand-in all the same: what
# it proves is the script's logic (order, refusals, what is written, what never reaches argv), not
# OpenBao's. The first real run of the Job is the proof of the rest.
#
# THE STAND-IN MUST BE THE FIRST `bao` ON PATH, and the test aborts before running anything if it is not:
# a real `bao` on the machine, with a real BAO_ADDR in the environment, must never be reached from here.
#
# Scenarios:
#   0. an empty key name, a malformed key name, an unknown mode: REFUSED before `bao` is called at all.
#   1. no transit engine, another engine at transit/, no kubernetes auth mount: REFUSED, nothing written.
#   2. first run: the eight policies BYTE FOR BYTE, the six k8s-auth roles bound to exactly one
#      ServiceAccount and one namespace, no login of the bootstrap and no token role, the two keys, one passphrase per namespace created once,
#      NO Proxmox token document; the passphrase is in no argv and in no output.
#   3. second run: everything re-asserted; the key and the passphrase unchanged.
#   4. role drift (a second ServiceAccount, a namespace selector, a second policy) is cleared by the next run. A server that
#      refuses the policy signer's role makes the Job red.
#   5. a policy changed by hand: REFUSED before anything is rewritten; the bootstrap is closed all the same.
#   5a. the same with the VM agent's policy; and when the vault keeps another one than it was given: the run ends at the check after the
#      write, with no role and no passphrase.
#   5b. the outgoing form of the bootstrap's policy: known, and this commit's written. One with a line more is REFUSED, and so
#      is that form under another policy's name. Only present mode is asked: absent mode ends before the guard and compares no
#      policy.
#   6. an exportable key: REFUSED before a policy or a role is written. The key of the agents' policy with any other setting:
#      REFUSED with the name of the setting, and never written to. A public half or a signature of another form: REFUSED,
#      with its length and its first characters and not the whole of it.
#   7. a key rename: refused without the previous name, accepted with it.
#   8. absent mode: refused without the confirm value, with the two logins of the bootstrap closed and nothing else
#      changed; with it, removes roles, policies and documents and keeps the two keys; the second confirm value removes the key
#      of the releases too, never the one of the agents' policy, and the next run with it says that the key is gone.
#   9. generation closed (site.yaml, state_encryption.may_generate: false): a present passphrase is left alone; a
#      missing one is REFUSED, and none is written.
#  10. the two logins of the bootstrap (site.yaml, bootstrap_login.open_until): no time, a time that is past, one that is
#      none and one more than twelve hours away leave neither role; an open one makes both, with every field; the same time
#      a day later does not open again, and one that was refused as too far away does; a closing run says the line that the
#      runbook has the reader look for, and an opening one does not; closing survives an interruption between the two
#      deletions, and a deletion that fails makes the Job red; a role that cannot be written leaves neither; the token role
#      of the earlier form goes.
#  11. the way back (`back`, below), with former Jobs that are made here: one that writes its own forms is a way back; one that
#      leaves a newer policy or a newer login as it is, and ends well, is none.
#
# With an argument it runs none of these. `back <manifest>` runs the Job of this commit and then the former one of <manifest> on the same
# vault. That one has to end with 0. Then each policy and each login that it writes is as it writes it on a new vault, and the keys and the
# passphrases are those of before. WHAT IT DOES NOT KNOW IT DOES NOT TAKE BACK: a policy, a login or a key that came with this commit stays,
# and the run names it. scripts/tests/test_relay_agent_iac_way_back.py asks for `back`, with the manifest of main.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
manifest="$here/../../kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

PY=python3
command -v python3 >/dev/null 2>&1 || PY=python
native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

fail() { echo "FAIL: $*" >&2; exit 1; }

# ---- the script under test, taken from the manifest ------------------------------------------------
script_of() { # <manifest> ; its provision.sh is what `run` runs from here on
  "$PY" - "$(native "$1")" "$(native "$work/provision.sh")" <<'PY'
import sys, yaml
manifest, out = sys.argv[1:3]
docs = [d for d in yaml.safe_load_all(open(manifest, encoding="utf-8")) if d]
cm = next(d for d in docs if d.get("kind") == "ConfigMap" and "provision.sh" in d.get("data", {}))
open(out, "w", encoding="utf-8", newline="\n").write(cm["data"]["provision.sh"])
PY
  bash -n "$work/provision.sh" || fail "the provision.sh of $1 does not parse"
}
script_of "$manifest"

# ---- the stand-in ----------------------------------------------------------------------------------
stubs="$work/stubs"
mkdir -p "$stubs"
cat >"$work/bao_stub.py" <<'PY'
"""A stand-in for the `bao` CLI: one JSON file is the vault. Exit codes follow the CLI (2 = error)."""
import base64, json, os, re, secrets, sys

sys.stdout.reconfigure(newline="\n")  # byte-exact answers on every platform
STATE = os.environ["STUB_BAO_STATE"]
LOG = os.environ["STUB_BAO_LOG"]
argv = sys.argv[1:]
with open(LOG, "a", encoding="utf-8", newline="\n") as fh:
    fh.write(json.dumps(argv) + "\n")
with open(STATE, encoding="utf-8") as fh:
    S = json.load(fh)


def save():
    with open(STATE, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(S, fh, indent=1, sort_keys=True)


def die(msg, code=2):
    sys.stderr.write(msg + "\n")
    sys.exit(code)


def out(text):
    sys.stdout.write(text)


def pretty(obj):
    out(json.dumps(obj, indent=2) + "\n")


if os.environ.get("STUB_BAO_FAIL") and " ".join(argv).startswith(os.environ["STUB_BAO_FAIL"]):
    die("stub: injected failure")

flags = [a for a in argv if a.startswith("-") and a != "-"]
words = [a for a in argv if not a.startswith("-") or a == "-"]
flag = lambda name: next((f.split("=", 1)[1] for f in flags if f.startswith(name + "=")), None)
as_json = flag("-format") == "json"
field = flag("-field")


def kv_pairs(items):
    pairs = {}
    for item in items:
        if "=" not in item:
            die("stub: not a k=v word: " + item)
        k, v = item.split("=", 1)
        pairs[k] = v
    return pairs


def split_list(value):
    return [v for v in value.split(",") if v]


def seconds(value):
    m = re.fullmatch(r"(\d+)([smh]?)", value)
    if not m:
        die("stub: not a duration: " + value)
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


cmd = words[0] if words else ""
rest = words[1:]

if cmd == "token" and rest[:1] == ["lookup"]:
    if S.get("sealed"):
        die("stub: sealed")
    out("ok\n")
elif cmd == "auth" and rest[:1] == ["list"]:
    pretty({name: {"type": name.rstrip("/")} for name in S["auth"]})
elif cmd == "secrets" and rest[:1] == ["list"]:
    pretty({name: {"type": m["type"]} for name, m in S["mounts"].items()})
elif cmd == "policy":
    sub, args = rest[0], rest[1:]
    if sub == "list":
        pretty(sorted(S["policies"]))
    elif sub == "read":
        if args[0] not in S["policies"]:
            die("stub: no policy named " + args[0])
        out(S["policies"][args[0]])
    elif sub == "write":
        if args[1] != "-":
            die("stub: policy write reads stdin only")
        S["policies"][args[0]] = sys.stdin.read()
        if os.environ.get("STUB_BAO_OTHER_POLICY") == args[0]:  # the vault keeps another one than it was given
            S["policies"][args[0]] += 'path "af/data/relay-agent-vm/*" { capabilities = ["read"] }\n'
        save()
        out("Success! Uploaded policy: %s\n" % args[0])
    elif sub == "delete":
        S["policies"].pop(args[0], None)
        save()
    else:
        die("stub: policy " + sub)
elif cmd == "kv":
    sub, args = rest[0], rest[1:]
    if flag("-mount") != "af":
        die("stub: kv needs -mount=af")
    if sub == "get":
        if args[0] not in S["kv"]:
            die("No value found at af/data/" + args[0])
        doc = S["kv"][args[0]]
        pretty({"data": None if doc is None else {"data": doc}})
    elif sub == "put":
        if flag("-cas") != "0":
            die("stub: only -cas=0 writes are expected")
        if args[0] in S["kv"]:
            die("check-and-set parameter did not match the current version")
        doc = {}
        for k, v in kv_pairs(args[1:]).items():
            doc[k] = sys.stdin.read() if v == "-" else v
        S["kv"][args[0]] = doc
        save()
        out("created\n")
    elif sub == "metadata" and args[0] == "delete":
        S["kv"].pop(args[1], None)
        save()
    else:
        die("stub: kv " + sub)
elif cmd == "write":
    path, pairs = rest[0], kv_pairs(rest[1:])
    if path.startswith("sys/tools/random/"):
        n = int(path.rsplit("/", 1)[1])
        if pairs.get("format") != "hex" or field != "random_bytes":
            die("stub: random is expected as -field=random_bytes format=hex")
        out(os.environ.get("STUB_BAO_RANDOM") or secrets.token_hex(n))
    elif path.startswith("auth/kubernetes/role/"):
        role = S["k8s_roles"].setdefault(path.rsplit("/", 1)[1], {})  # an update keeps omitted fields
        for k, v in pairs.items():
            role[k] = split_list(v) if k in ("bound_service_account_names", "bound_service_account_namespaces",
                                             "token_policies", "token_bound_cidrs") else v
        save()
    elif path.startswith("auth/token/roles/"):
        role = S["token_roles"].setdefault(path.rsplit("/", 1)[1], {"period": 0, "explicit_max_ttl": 0})
        for k, v in pairs.items():
            if k in ("allowed_policies", "disallowed_policies", "allowed_policies_glob",
                     "disallowed_policies_glob", "allowed_entity_aliases", "token_bound_cidrs"):
                role[k] = split_list(v)
            elif k in ("orphan", "renewable", "token_no_default_policy"):
                role[k] = v == "true"
            elif k in ("token_explicit_max_ttl", "token_period"):
                role[k] = seconds(v)
            elif k == "token_num_uses":
                role[k] = int(v)
            else:
                role[k] = v
        save()
    elif re.fullmatch(r"transit/keys/[^/]+/config", path):
        key = S["transit_keys"].get(path.split("/")[2])
        if key is None:
            die("stub: no such key")
        key["deletion_allowed"] = pairs.get("deletion_allowed") == "true"
        save()
    elif re.fullmatch(r"transit/keys/[^/]+", path):
        if "-f" not in flags:
            die("stub: key creation is expected with -f")
        name = path.split("/")[2]
        if name not in S["transit_keys"]:  # creating an existing key is a no-op
            S["transit_keys"][name] = {
                "type": pairs.get("type", "aes256-gcm96"),
                "exportable": pairs.get("exportable") == "true",
                "allow_plaintext_backup": pairs.get("allow_plaintext_backup") == "true",
                "deletion_allowed": False,
                "imported_key": False,
                "auto_rotate_period": seconds(pairs.get("auto_rotate_period", "0")),
                "public_key": secrets.token_hex(8),
            }
            if pairs.get("type") == "ed25519":  # 32 bytes in base64
                S["transit_keys"][name]["public_key"] = os.environ.get("STUB_BAO_HALF") or base64.b64encode(secrets.token_bytes(32)).decode()
            save()
    elif re.fullmatch(r"transit/sign/[^/]+", path):
        if S["transit_keys"].get(path.split("/")[2], {}).get("type") != "ed25519" or field != "signature":
            die("stub: only the ed25519 key signs on this path, and -field=signature is expected")
        base64.b64decode(pairs["input"], validate=True)
        out(os.environ.get("STUB_BAO_SIGNATURE") or "vault:v1:" + base64.b64encode(secrets.token_bytes(64)).decode())
    else:
        die("stub: unexpected write to " + path)
elif cmd == "list":
    names = {"auth/kubernetes/role": "k8s_roles", "auth/token/roles": "token_roles", "transit/keys": "transit_keys"}
    if rest[0] not in names or not as_json:
        die("stub: unexpected list of " + rest[0])
    if not S[names[rest[0]]]:  # measured on 2.6.6: an empty list is `{}` with exit code 2
        out("{}\n")
        sys.exit(2)
    pretty(sorted(S[names[rest[0]]]))
elif cmd == "read":
    path = rest[0]
    if path.startswith("sys/mounts/"):
        name = path.split("/", 2)[2] + "/"
        if name not in S["mounts"]:
            die("stub: no mount " + name)
        pretty({"data": S["mounts"][name]})
    elif path.startswith("auth/kubernetes/role/"):
        role = S["k8s_roles"].get(path.rsplit("/", 1)[1])
        if role is None:
            die("stub: no role")
        if as_json:  # as 2.6.6 answers: seconds, numbers and booleans, and every field that was never written
            shown = {"alias_name_source": "serviceaccount_uid", "bound_service_account_namespace_selector": "", "token_bound_cidrs": [],
                     "token_ttl": 0, "token_max_ttl": 0, "token_explicit_max_ttl": 0, "token_period": 0, "token_num_uses": 0,
                     "token_no_default_policy": False, "token_strictly_bind_ip": False, "token_type": "default"}
            for k, v in role.items():
                if k != "audience" or v:
                    shown[k] = (seconds(v) if k.endswith("_ttl") or k == "token_period" else int(v) if k == "token_num_uses"
                                else v == "true" if v in ("true", "false") else v)
            pretty({"data": shown})
            sys.exit(0)
        value = role.get(field, "")
        out("[%s]" % " ".join(value) if isinstance(value, list) else str(value))
    elif path.startswith("auth/token/roles/"):
        role = S["token_roles"].get(path.rsplit("/", 1)[1])
        if role is None:
            die("stub: no token role")
        shown = {k: v for k, v in role.items() if not (k in ("token_num_uses",) and v == 0)
                 and not (k == "token_bound_cidrs" and v == [])}
        pretty({"data": shown})
    elif path.startswith("transit/keys/"):
        key = S["transit_keys"].get(path.split("/")[2])
        if key is None:
            die("stub: no key")
        pretty({"data": key})
    else:
        die("stub: unexpected read of " + path)
elif cmd == "delete":
    path = rest[0]
    if path.startswith("auth/kubernetes/role/"):
        S["k8s_roles"].pop(path.rsplit("/", 1)[1], None)
    elif path.startswith("auth/token/roles/"):
        S["token_roles"].pop(path.rsplit("/", 1)[1], None)
    elif path.startswith("transit/keys/"):
        key = S["transit_keys"].get(path.split("/")[2])
        if key is not None and not key["deletion_allowed"]:
            die("stub: deletion is not allowed for this key")
        S["transit_keys"].pop(path.split("/")[2], None)
    else:
        die("stub: unexpected delete of " + path)
    save()
else:
    die("stub: unexpected command: " + " ".join(argv))
PY
cat >"$stubs/bao" <<STUB
#!/usr/bin/env bash
exec "$PY" "$(native "$work/bao_stub.py")" "\$@"
STUB
cat >"$stubs/date" <<STUB
#!/bin/sh
# The clock of the Job: the real one, or STUB_DATE_LATER seconds later.
[ "\$*" = "-u +%s" ] && [ -n "\${STUB_DATE_LATER:-}" ] && exec printf '%s\\n' "\$((\$("$(command -v date)" -u +%s) + STUB_DATE_LATER))"
exec "$(command -v date)" "\$@"
STUB
chmod +x "$stubs/bao" "$stubs/date"

# THE GUARD: the stand-in is the first `bao` on PATH, by POSIX path, or nothing runs.
PATH="$stubs:$PATH"
export PATH
hash -r
resolved="$(command -v bao || true)"
[ "$resolved" = "$stubs/bao" ] || fail "the stand-in is not the first bao on PATH (found: ${resolved:-none}); refusing to run"
# No real address or token may be in the environment of anything started below.
unset BAO_ADDR BAO_TOKEN BAO_CACERT VAULT_ADDR VAULT_TOKEN

export STUB_BAO_STATE STUB_BAO_LOG
STUB_BAO_STATE="$(native "$work/vault.json")"
STUB_BAO_LOG="$(native "$work/argv.log")"

fresh_vault() { # [transit type] [with kubernetes auth: yes|no] [with transit: yes|no]
  local ttype="${1:-transit}" k8s="${2:-yes}" transit="${3:-yes}"
  "$PY" - "$STUB_BAO_STATE" "$ttype" "$k8s" "$transit" <<'PY'
import json, sys
path, ttype, k8s, transit = sys.argv[1:5]
state = {
    "auth": {"token/": {}, **({"kubernetes/": {}} if k8s == "yes" else {})},
    "mounts": {"af/": {"type": "kv", "options": {"version": "2"}}, "sys/": {"type": "system"}},
    "policies": {"default": "", "root": ""},
    "k8s_roles": {}, "token_roles": {}, "transit_keys": {},
    "kv": {"estate/registry": {"ci_password": "marker"}},
}
if transit == "yes":
    state["mounts"]["transit/"] = {"type": ttype, "options": None}
json.dump(state, open(path, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
  : >"$work/argv.log"
}
state() { "$PY" -c 'import json,sys; s=json.load(open(sys.argv[1],encoding="utf-8")); print(eval(sys.argv[2]))' "$STUB_BAO_STATE" "$1"; }
snapshot() { "$PY" -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1],encoding="utf-8")),sort_keys=True))' "$STUB_BAO_STATE"; }

N=0
KEYNAME=relay-agent-host-release
run() { # env words... ; runs the script with exactly these variables
  N=$((N + 1))
  env "$@" sh "$work/provision.sh" >"$work/run.$N" 2>&1
}
expect() { grep -q -- "$1" "$work/run.$N" || { cat "$work/run.$N" >&2; fail "run $N: expected '$1'"; }; }
present() { run RELAY_AGENT_IAC_PROVISION_MODE=present RELAY_AGENT_HOST_SIGNING_KEY="$KEYNAME" RELAY_AGENT_IAC_STATE_MAY_GENERATE=true "$@"; }
in_hours() { "$PY" -c 'import sys,time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600 * float(sys.argv[1]))))' "$1" | tr -d '\r'; }
unchanged_since() { [ "$(snapshot)" = "$1" ] || fail "$2: a refused run changed the vault"; }

# ---- the way back, alone -------------------------------------------------------------------------------
way_back() { # <manifest> ; the Job of this commit, and then the former one of <manifest>, which is asked first what it writes on a new vault
  script_of "$1"
  fresh_vault
  present || { cat "$work/run.$N" >&2; fail "back: the Job of $1, on a new vault"; }
  snapshot >"$work/alone.json"
  script_of "$manifest"
  fresh_vault
  present || { cat "$work/run.$N" >&2; fail "back: the Job of this commit, on a new vault"; }
  snapshot >"$work/forward.json"
  script_of "$1"
  present || { cat "$work/run.$N" >&2; fail "back: the Job of $1 does not run on the vault that the Job of this commit leaves"; }
  snapshot >"$work/back.json"
  "$PY" - "$(native "$work/alone.json")" "$(native "$work/forward.json")" "$(native "$work/back.json")" <<'PY' || fail "back: the Job of $1 runs, and does not bring the vault back"
import json, sys
alone, forward, back = (json.load(open(path, encoding="utf-8")) for path in sys.argv[1:])
WRITTEN, MADE_ONCE = ("policies", "k8s_roles", "token_roles"), ("transit_keys", "kv")
wrong = [f"{kind}/{name}: {back[kind].get(name)!r}, and on a new vault it writes {value!r}"
         for kind in WRITTEN for name, value in alone[kind].items() if back[kind].get(name) != value]
wrong += [f"{kind}/{name}: it is not there" for kind in MADE_ONCE for name in alone[kind] if name not in back[kind]]
wrong += [f"{kind}/{name}: another one than before, or gone" for kind in MADE_ONCE for name, value in forward[kind].items() if back[kind].get(name) != value]
print("\n".join(wrong) or "the former Job brings back what it writes itself, and the keys and the passphrases are the same")
left = [f"{kind}/{name}" for kind in WRITTEN + MADE_ONCE for name in back[kind] if name not in alone[kind]]
print("it does not know, and leaves:", ", ".join(left) or "nothing")
sys.exit(bool(wrong))
PY
}
if [ "$#" -gt 0 ]; then
  [ "$#" = 2 ] && [ "$1" = back ] || fail "usage: test-relay-agent-iac-provision.sh [back <manifest>]"
  way_back "$2"
  echo "test-relay-agent-iac-provision: OK, the way back is open"
  exit 0
fi

# ---- 0. inputs refused before `bao` is called ----------------------------------------------------------
fresh_vault
before="$(snapshot)"
if run RELAY_AGENT_IAC_PROVISION_MODE=present RELAY_AGENT_HOST_SIGNING_KEY=; then fail "an empty key name must be refused"; fi
expect "REFUSING: RELAY_AGENT_HOST_SIGNING_KEY is empty"
if run RELAY_AGENT_IAC_PROVISION_MODE=present; then fail "an unset key name must be refused"; fi
expect "REFUSING: RELAY_AGENT_HOST_SIGNING_KEY is empty"
for bad in 'Relay-Key' 'ab' 'key_name' '9key' 'key-' 'a/b' 'key name' "$(printf 'k%.0s' $(seq 1 64))"; do
  if run RELAY_AGENT_IAC_PROVISION_MODE=present RELAY_AGENT_HOST_SIGNING_KEY="$bad"; then fail "key name '$bad' must be refused"; fi
  expect "REFUSING: RELAY_AGENT_HOST_SIGNING_KEY is not a valid transit key name"
done
if run RELAY_AGENT_IAC_PROVISION_MODE=sideways RELAY_AGENT_HOST_SIGNING_KEY="$KEYNAME"; then fail "an unknown mode must be refused"; fi
expect "REFUSING: RELAY_AGENT_IAC_PROVISION_MODE must be"
if run RELAY_AGENT_HOST_SIGNING_KEY="$KEYNAME"; then fail "an unset mode must be refused"; fi
expect "REFUSING: RELAY_AGENT_IAC_PROVISION_MODE must be"
[ ! -s "$work/argv.log" ] || { cat "$work/argv.log" >&2; fail "0: bao was called before the inputs were accepted"; }
unchanged_since "$before" 0
echo "0: empty or malformed key name, unknown mode -> refused before bao is called"

# ---- 1. mounts this Job does not own -------------------------------------------------------------------
fresh_vault transit yes no
before="$(snapshot)"
if present; then fail "a run without the transit engine must be refused"; fi
expect "the transit/ engine is absent"
unchanged_since "$before" 1a
fresh_vault kv
before="$(snapshot)"
if present; then fail "another engine at transit/ must be refused"; fi
expect "REFUSING: transit/ is mounted, but not as a transit engine"
unchanged_since "$before" 1b
fresh_vault transit no
before="$(snapshot)"
if present; then fail "a run without the kubernetes auth mount must be refused"; fi
expect "the kubernetes/ auth mount is absent"
unchanged_since "$before" 1c
fresh_vault
before="$(snapshot)"
if STUB_BAO_FAIL="token lookup" present; then fail "an unreachable vault must be refused"; fi
expect "openbao unreachable/sealed"
unchanged_since "$before" 1d
echo "1: no transit engine, another engine at transit/, no kubernetes auth, unreachable vault -> refused, nothing written"

# ---- 2. first run --------------------------------------------------------------------------------------
fresh_vault
present || { cat "$work/run.$N" >&2; fail "first run"; }
expect "policy af-app-relay-agent-iac-sdn absent"
expect "no Proxmox token written"

want_policy() { # <name> ; expected document on stdin, compared BYTE FOR BYTE
  cat >"$work/want.policy"
  "$PY" - "$STUB_BAO_STATE" "$1" "$(native "$work/want.policy")" <<'PY' || fail "policy $1 is not byte-for-byte the reviewed document"
import json, sys
state, name, want = sys.argv[1:4]
got = json.load(open(state, encoding="utf-8"))["policies"].get(name)
exp = open(want, encoding="utf-8", newline="").read()
if got != exp:
    sys.stderr.write("policy %s\n--- got ---\n%r\n--- want ---\n%r\n" % (name, got, exp))
    sys.exit(1)
PY
}
check_policies() { # <key name>
  want_policy af-app-relay-agent-iac-sdn <<'P'
path "af/data/relay-agent-iac/pve-sdn" { capabilities = ["read"] }
path "af/data/relay-agent-iac/state-encryption-sdn" { capabilities = ["read"] }
P
  want_policy af-app-relay-agent-iac-vm <<'P'
path "af/data/relay-agent-iac/pve-vm" { capabilities = ["read"] }
path "af/data/relay-agent-iac/state-encryption-vm" { capabilities = ["read"] }
P
  want_policy af-app-relay-agent-vm-gate <<'P'
path "af/data/relay-agent-vm/provider-test" { capabilities = ["read"] }
P
  want_policy af-app-relay-vm-agent <<'P'
path "af/data/relay-agent-vm/provider" { capabilities = ["read"] }
P
  want_policy relay-agent-iac-bootstrap <<'P'
path "af/data/relay-agent-iac/pve-sdn" { capabilities = ["create", "update"] }
path "af/data/relay-agent-iac/pve-vm" { capabilities = ["create", "update"] }
path "af/data/relay-agent-vm/provider-test" { capabilities = ["create", "update"] }
path "af/data/relay-agent-vm/provider" { capabilities = ["create", "update"] }
path "af/data/relay-agent-iac/host-facts" { capabilities = ["create", "update"] }
path "auth/token/lookup-self" { capabilities = ["read"] }
path "sys/capabilities-self" { capabilities = ["update"] }
path "auth/kubernetes/role/af-app-relay-agent-iac-sdn" { capabilities = ["read"] }
path "auth/kubernetes/role/af-app-relay-agent-iac-vm" { capabilities = ["read"] }
path "auth/kubernetes/role/af-app-relay-agent-vm-gate" { capabilities = ["read"] }
path "auth/kubernetes/role/af-app-relay-vm-agent" { capabilities = ["read"] }
path "auth/kubernetes/role/relay-agent-host-signer" { capabilities = ["read"] }
path "af/metadata/relay-agent-iac/state-encryption-sdn" { capabilities = ["read"] }
path "af/metadata/relay-agent-iac/state-encryption-vm" { capabilities = ["read"] }
path "auth/token/revoke-self" { capabilities = ["update"] }
P
  want_policy relay-agent-host-signer <<P
path "transit/sign/$1/sha2-256" { capabilities = ["update"] }
path "transit/keys/$1" { capabilities = ["read"] }
path "af/data/relay-agent-iac/host-facts" { capabilities = ["read"] }
P
  want_policy relay-agent-release-key-read <<P
path "transit/keys/$1" { capabilities = ["read"] }
P
  want_policy relay-agent-policy-signer <<'P'
path "transit/sign/relay-fleet-policy" { capabilities = ["update"] }
path "transit/keys/relay-fleet-policy" { capabilities = ["read"] }
P
  [ "$(state 'sorted(s["policies"])')" = "['af-app-relay-agent-iac-sdn', 'af-app-relay-agent-iac-vm', 'af-app-relay-agent-vm-gate', 'af-app-relay-vm-agent', 'default', 'relay-agent-host-signer', 'relay-agent-iac-bootstrap', 'relay-agent-policy-signer', 'relay-agent-release-key-read', 'root']" ] ||
    fail "the run wrote a policy it does not own: $(state 'sorted(s["policies"])')"
}
check_roles() {
  [ "$(state 'sorted(s["k8s_roles"])')" = "['af-app-relay-agent-iac-sdn', 'af-app-relay-agent-iac-vm', 'af-app-relay-agent-vm-gate', 'af-app-relay-vm-agent', 'relay-agent-host-signer', 'relay-agent-policy-signer']" ] || fail "k8s-auth roles: $(state 'sorted(s["k8s_roles"])')"
  local role sa ns aud
  for row in "af-app-relay-agent-iac-sdn relay-agent-iac-sdn-eso relay-agent-sdn" "af-app-relay-agent-iac-vm relay-agent-iac-vm-eso relay-agent-vm" \
    "af-app-relay-agent-vm-gate relay-agent-gate-eso relay-agent-gate" \
    "af-app-relay-vm-agent relay-vm-agent-eso relay-vm-agent" \
    "relay-agent-host-signer relay-agent-host-signer relay-agent-release"; do
    read -r role sa ns <<<"$row"
    [ "$(state "s['k8s_roles']['$role']['bound_service_account_names']")" = "['$sa']" ] || fail "$role: ServiceAccounts $(state "s['k8s_roles']['$role']['bound_service_account_names']")"
    [ "$(state "s['k8s_roles']['$role']['bound_service_account_namespaces']")" = "['$ns']" ] || fail "$role: namespaces"
    [ "$(state "s['k8s_roles']['$role']['bound_service_account_namespace_selector']")" = "" ] || fail "$role: namespace selector"
    [ "$(state "s['k8s_roles']['$role']['token_policies']")" = "['$role']" ] || fail "$role: policies"
    [ "$(state "s['k8s_roles']['$role']['token_bound_cidrs']")" = "[]" ] || fail "$role: CIDRs"
    [ "$(state "s['k8s_roles']['$role']['token_ttl']")" = "1h" ] || fail "$role: token TTL"
    [ "$(state "s['k8s_roles']['$role']['alias_name_source']")" = "serviceaccount_uid" ] || fail "$role: alias source"
    case "$role" in af-app-relay-vm-agent) aud=openbao-relay-vm-agent ends="1h 1h" ;; *) aud='' ends="None None" ;; esac
    [ "$(state "s['k8s_roles']['$role']['audience']")" = "$aud" ] || fail "$role: audience"
    [ "$(state "s['k8s_roles']['$role'].get('token_max_ttl')") $(state "s['k8s_roles']['$role'].get('token_explicit_max_ttl')")" = "$ends" ] ||
      fail "$role: when its token ends for good"
  done
  short_login_is relay-agent-policy-signer relay-agent-release openbao-relay-fleet-policy 2
}
short_login_is() { # <role> <namespace> <audience> <requests> ; every field of a login of ten minutes
  [ "$(state "json.dumps(s['k8s_roles'].get('$1'), sort_keys=True)")" = "$("$PY" - "$@" <<'PY' | tr -d '\r'
import json, sys
name, namespace, audience, uses = sys.argv[1:5]
print(json.dumps({
    "bound_service_account_names": [name], "bound_service_account_namespaces": [namespace],
    "bound_service_account_namespace_selector": "", "audience": audience, "alias_name_source": "serviceaccount_uid",
    "token_policies": [name], "token_no_default_policy": "true", "token_type": "service", "token_ttl": "10m",
    "token_max_ttl": "10m", "token_explicit_max_ttl": "10m", "token_period": "0", "token_bound_cidrs": [],
    "token_num_uses": uses, "token_strictly_bind_ip": "false"}, sort_keys=True))
PY
)" ] || fail "the login $1 is not the reviewed one: $(state "s['k8s_roles'].get('$1')")"
}
LOGINS="relay-agent-iac-bootstrap relay-agent-release-key-read"
check_closed() { # neither login, and no token role: the six roles are check_roles'
  [ "$(state 's["token_roles"]')" = "{}" ] || fail "token roles: $(state 'sorted(s["token_roles"])')"
  local role
  for role in $LOGINS; do
    [ "$(state "'$role' in s['k8s_roles']")" = False ] || fail "$1: the login $role is there"
  done
}
seed_logins() { # both logins and the token role of the earlier form, as somebody might find them
  "$PY" - "$STUB_BAO_STATE" <<'PY'
import json, sys
p = sys.argv[1]
s = json.load(open(p, encoding="utf-8"))
for name in ("relay-agent-iac-bootstrap", "relay-agent-release-key-read"):
    s["k8s_roles"][name] = {"bound_service_account_names": ["*"], "token_policies": [name, "default"], "token_ttl": "24h"}
s["token_roles"]["relay-agent-iac-bootstrap"] = {"allowed_policies": ["relay-agent-iac-bootstrap"]}
json.dump(s, open(p, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
}
check_key() { # <key name>
  [ "$(state "s['transit_keys']['$1']['type']")" = "${2:-ecdsa-p256}" ] || fail "key type of $1"
  [ "$(state "(s['transit_keys']['$1']['exportable'], s['transit_keys']['$1']['allow_plaintext_backup'], s['transit_keys']['$1']['deletion_allowed'])")" = "(False, False, False)" ] || fail "key settings"
}
check_kv() {
  # The estate document that was there, plus the two state passphrases; no Proxmox token document.
  [ "$(state 'sorted(s["kv"])')" = "['estate/registry', 'relay-agent-iac/state-encryption-sdn', 'relay-agent-iac/state-encryption-vm']" ] || fail "KV documents: $(state 'sorted(s["kv"])')"
  "$PY" - "$STUB_BAO_STATE" <<'PY' || fail "the passphrases are not two different values of 64 lowercase hex characters"
import json, re, sys
kv = json.load(open(sys.argv[1], encoding="utf-8"))["kv"]
docs = [kv[f"relay-agent-iac/state-encryption-{unit}"] for unit in ("sdn", "vm")]
good = all(list(doc) == ["passphrase"] and re.fullmatch("[0-9a-f]{64}", doc["passphrase"]) for doc in docs)
sys.exit(0 if good and docs[0] != docs[1] else 1)
PY
}
check_policies "$KEYNAME"
check_roles
check_closed "the first run"
check_key "$KEYNAME"
check_key relay-fleet-policy ed25519
[ "$(state 'len(s["transit_keys"])')" = 2 ] || fail "another key was made"
check_kv
for unit in sdn vm; do
  passphrase="$(state "s['kv']['relay-agent-iac/state-encryption-$unit']['passphrase']")"
  if grep -qF "$passphrase" "$work/argv.log"; then fail "a passphrase reached a bao command line"; fi
  for f in "$work"/run.*; do
    if grep -qF "$passphrase" "$f"; then fail "a passphrase reached the script's output ($f)"; fi
  done
done
if grep -q 'pve-sdn\|pve-vm\|provider' "$work/argv.log"; then fail "present mode addressed a Proxmox token document"; fi
echo "2: eight policies byte for byte, six single-binding k8s-auth roles, no login of the bootstrap, two keys, passphrase once; no token document; passphrase in no argv or output"

# ---- 3. second run -------------------------------------------------------------------------------------
before="$(snapshot)"
present || { cat "$work/run.$N" >&2; fail "second run"; }
expect "policy relay-agent-host-signer matches a reviewed form"
expect "af/relay-agent-iac/state-encryption-sdn already exists"
expect "af/relay-agent-iac/state-encryption-vm already exists"
[ "$(snapshot)" = "$before" ] || fail "the second run changed the vault"
echo "3: second run re-asserts everything; key and passphrase unchanged"

# ---- 4. role drift is cleared ----------------------------------------------------------------------------
"$PY" - "$STUB_BAO_STATE" <<'PY'
import json, sys
p = sys.argv[1]
s = json.load(open(p, encoding="utf-8"))
r = s["k8s_roles"]["af-app-relay-agent-iac-vm"]
r["bound_service_account_names"] += ["default"]
r["bound_service_account_namespaces"] += ["relay-agent-sdn"]
r["bound_service_account_namespace_selector"] = '{"matchLabels":{"x":"y"}}'
r["token_policies"] += ["af-app-relay-agent-iac-sdn"]
g = s["k8s_roles"]["af-app-relay-agent-vm-gate"]
g["bound_service_account_names"] += ["relay-agent-iac-vm-eso"]
g["token_policies"] += ["af-app-relay-agent-iac-vm"]
u = s["k8s_roles"]["relay-agent-host-signer"]
u["bound_service_account_names"] += ["default"]
u["bound_service_account_namespaces"] += ["relay-agent-vm"]
s["k8s_roles"]["af-app-relay-vm-agent"]["audience"] = ""
s["k8s_roles"]["relay-agent-policy-signer"].update(audience="", token_policies=["relay-agent-policy-signer", "default"], token_ttl="24h",
                                                   token_num_uses="0", token_period="24h", bound_service_account_namespaces=["*"])
s["k8s_roles"]["af-app-relay-agent-iac-sdn"]["audience"] = "somebody-elses"
json.dump(s, open(p, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
present || { cat "$work/run.$N" >&2; fail "drift run"; }
check_roles
# The policy signer's role, which the server refuses to write or does not give back: the Job ends red there, and goes no further.
for refuses in write "read -format=json"; do
  fresh_vault
  if STUB_BAO_FAIL="$refuses auth/kubernetes/role/relay-agent-policy-signer" present; then fail "4: a login of the policy signer that is not written must make the Job red"; fi
  expect "auth/kubernetes/role/relay-agent-policy-signer is not the login that is written here; aborting"
  [ "$(state 'sorted(s["kv"])')" = "['estate/registry']" ] || fail "4: the run went on after it"
done
echo "4: role drift (ServiceAccount, namespace, selector, policy) -> cleared; a role of the policy signer that is refused -> red"

# ---- 5. a policy changed by hand -------------------------------------------------------------------------
"$PY" - "$STUB_BAO_STATE" <<'PY'
import json, sys
p = sys.argv[1]
s = json.load(open(p, encoding="utf-8"))
s["policies"]["af-app-relay-agent-iac-sdn"] += 'path "af/data/relay-agent-iac/pve-vm" { capabilities = ["read"] }\n'
json.dump(s, open(p, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
before="$(snapshot)"
seed_logins
if present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$(in_hours 3)"; then fail "a drifted policy must be refused"; fi
expect "REFUSING: policy af-app-relay-agent-iac-sdn"
unchanged_since "$before" 5
echo "5: drifted policy -> refused, nothing rewritten, and the bootstrap is closed although its time is open"

# ---- 5a. the policy of the VM agent's login, before the write and after it --------------------------------
fresh_vault
"$PY" - "$STUB_BAO_STATE" <<'PY'
import json, sys
p = sys.argv[1]
s = json.load(open(p, encoding="utf-8"))
s["policies"]["af-app-relay-vm-agent"] = 'path "af/data/relay-agent-vm/*" { capabilities = ["read"] }\n'
json.dump(s, open(p, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
before="$(snapshot)"
if present; then fail "5a: another policy of the VM agent's login must be refused"; fi
expect "REFUSING: policy af-app-relay-vm-agent does not match"
unchanged_since "$before" 5a
fresh_vault
if present STUB_BAO_OTHER_POLICY=af-app-relay-vm-agent; then fail "5a: a policy that reads back otherwise must end the run"; fi
expect "policy af-app-relay-vm-agent is not the desired document after writing"
later="$(state '(s["k8s_roles"], sorted(s["kv"]))')"
[ "$later" = "({}, ['estate/registry'])" ] || fail "5a: the run went on after the check: $later"
echo "5a: another policy of the VM agent's login -> refused before the write; one that reads back otherwise -> no role, no passphrase"

# ---- 5b. the outgoing form of the bootstrap's policy -------------------------------------------------------
outgoing() { # <policy> [<one more line>] ; the bootstrap's policy without the right on the VM agent's login, as <policy>
  "$PY" - "$STUB_BAO_STATE" "$@" <<'PY'
import json, sys
p, name = sys.argv[1:3]
s = json.load(open(p, encoding="utf-8"))
before, after = s["policies"]["relay-agent-iac-bootstrap"].split('path "auth/kubernetes/role/af-app-relay-vm-agent" { capabilities = ["read"] }\n')
s["policies"][name] = before + after + "".join(sys.argv[3:])
json.dump(s, open(p, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
}
says="LATER FORM: policy" # of any policy
grep -q "echo \"$says " "$work/provision.sh" || fail "5b: the Job does not have the words that are looked for here"
fresh_vault
present || { cat "$work/run.$N" >&2; fail "run before the outgoing form"; }
before="$(snapshot)"
outgoing relay-agent-iac-bootstrap
[ "$(snapshot)" != "$before" ] || fail "5b: the outgoing form is not another one"
present || { cat "$work/run.$N" >&2; fail "5b: the outgoing form must be known"; }
expect "^policy relay-agent-iac-bootstrap matches a reviewed form"
check_policies "$KEYNAME"
[ "$(snapshot)" = "$before" ] || fail "5b: the run must write this commit's form"
if grep -q "$says" "$work/run.$N"; then fail "5b: no form of a later change is named here"; fi
refused_form() { # <what> <policy> <arguments of outgoing>
  local what="$1" policy="$2"
  shift
  outgoing "$@"
  before="$(snapshot)"
  if present; then fail "5b: $what must be refused"; fi
  expect "REFUSING: policy $policy does not match"
  unchanged_since "$before" "5b, $what"
  fresh_vault
  present || fail "5b: a fresh run after $what"
}
refused_form "one more line" relay-agent-iac-bootstrap 'path "af/data/*" { capabilities = ["read"] }
'
refused_form "the form under another policy's name" af-app-relay-agent-vm-gate
echo "5b: the outgoing form of the bootstrap's policy -> known, and this commit's written; every form beside it -> refused, nothing written"

# ---- 6. an exportable key --------------------------------------------------------------------------------
fresh_vault
"$PY" - "$STUB_BAO_STATE" "$KEYNAME" <<'PY'
import json, sys
p, name = sys.argv[1:3]
s = json.load(open(p, encoding="utf-8"))
s["transit_keys"][name] = {"type": "ecdsa-p256", "exportable": True, "allow_plaintext_backup": False,
                           "deletion_allowed": False, "public_key": "x"}
json.dump(s, open(p, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
before="$(snapshot)"
if present; then fail "an exportable key must be refused"; fi
expect "REFUSING: transit key $KEYNAME exists with settings other than"
unchanged_since "$before" 6
# The key of the agents' policy, with one setting that is not the reviewed one: the refusal names it, and the key gets no write.
for setting in type exportable allow_plaintext_backup deletion_allowed imported_key auto_rotate_period; do
  fresh_vault
  "$PY" - "$STUB_BAO_STATE" "$setting" <<'PY'
import json, sys
p, setting = sys.argv[1:3]
s = json.load(open(p, encoding="utf-8"))
key = {"type": "ed25519", "exportable": False, "allow_plaintext_backup": False, "deletion_allowed": False, "imported_key": False,
       "auto_rotate_period": 0, "public_key": "x"}
key[setting] = {"type": "ecdsa-p256", "auto_rotate_period": 2592000}.get(setting, True)
s["transit_keys"]["relay-fleet-policy"] = key
json.dump(s, open(p, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
  before="$(state "s['transit_keys']['relay-fleet-policy'], s['policies'], s['k8s_roles']")"
  if present; then fail "the key of the agents' policy with another $setting must be refused"; fi
  expect "REFUSING: transit key relay-fleet-policy exists with another setting"
  expect "Not as it is written here: $setting\."
  [ "$(state "s['transit_keys']['relay-fleet-policy'], s['policies'], s['k8s_roles']")" = "$before" ] || fail "6: a refused run changed the key, or wrote a policy or a role"
  if grep -q '"write".*transit/[a-z]*/relay-fleet-policy' "$work/argv.log"; then fail "6: a key that is there got a write"; fi
done
# The two forms. What is refused is named by its length and its first characters.
b64() { "$PY" -c 'import base64,sys; print(base64.b64encode(bytes(int(sys.argv[1]))).decode())' "$1" | tr -d '\r'; }
form_refused() { # <what the refusal says> <the value that must not be in it whole> NAME=value
  fresh_vault
  if present "$3"; then fail "6: a wrong form must be refused: $1"; fi
  expect "$1"
  if grep -qF -- "$2" "$work/run.$N"; then fail "6: the refusal prints the value"; fi
  [ "$(state '(sorted(s["policies"]), s["k8s_roles"])')" = "(['default', 'root'], {})" ] || fail "6: a policy or a role was written"
}
for bytes in 31 33 91; do
  form_refused "the public half of relay-fleet-policy is not 32 bytes in base64: .* characters" "$(b64 $bytes)" STUB_BAO_HALF="$(b64 $bytes)"
  expect "'AAAAAAAAAA', $bytes bytes"
done
form_refused "is not 32 bytes in base64: 26 characters" "-----BEGIN-PUBLIC-KEY-----" STUB_BAO_HALF="-----BEGIN-PUBLIC-KEY-----"
expect "'-----BEGIN', none bytes"
form_refused "a signature of relay-fleet-policy is not vault:v<version>: and 64 bytes" "vault:v1:$(b64 63)" STUB_BAO_SIGNATURE="vault:v1:$(b64 63)"
expect "begin with 'vault:v1:A', 63 bytes"
# Values from which a decoder can get the right number of bytes, and which are no base64 of them: a space inside, one more `=` at the end, and a
# last character with a bit that belongs to no byte.
malformed() { case "$1" in space) sed 's/^A/A /' ;; more) sed 's/$/=/' ;; bit) sed 's/A\(=*\)$/B\1/' ;; esac; }
for what in space more bit; do
  half="$(b64 32 | malformed $what)" sig="vault:v1:$(b64 64 | malformed $what)"
  form_refused "the public half of relay-fleet-policy is not 32 bytes in base64: ${#half} characters" "$half" STUB_BAO_HALF="$half"
  expect "', none bytes"
  form_refused "a signature of relay-fleet-policy is not vault:v<version>: and 64 bytes" "$sig" STUB_BAO_SIGNATURE="$sig"
  expect "', none bytes behind the last colon"
done
for prefix in bao:v1: vault:v: vault:v1:v2: vault:1: "" vault:vnone: vault:v0: vault:v01: vault:v1234567890:; do
  form_refused "a signature of relay-fleet-policy is not vault:v<version>: and 64 bytes" "$prefix$(b64 64)" STUB_BAO_SIGNATURE="$prefix$(b64 64)"
done
for version in 10 123456789; do
  fresh_vault
  present STUB_BAO_SIGNATURE="vault:v$version:$(b64 64)" || { cat "$work/run.$N" >&2; fail "6: a signature of version $version must be taken"; }
done
fresh_vault
if run RELAY_AGENT_IAC_PROVISION_MODE=present RELAY_AGENT_HOST_SIGNING_KEY=relay-fleet-policy; then fail "6: one name for both keys must be refused"; fi
expect "REFUSING: RELAY_AGENT_HOST_SIGNING_KEY is relay-fleet-policy"
[ ! -s "$work/argv.log" ] || fail "6: bao was called for it"
echo "6: exportable key -> refused, no policy and no role written; the key of the agents' policy: every other setting refused by its name, never changed, and the two forms are checked"

# ---- 7. a key rename -------------------------------------------------------------------------------------
fresh_vault
present || { cat "$work/run.$N" >&2; fail "run before the rename"; }
before="$(snapshot)"
if run RELAY_AGENT_IAC_PROVISION_MODE=present RELAY_AGENT_HOST_SIGNING_KEY=relay-agent-host-release-2; then fail "a rename without the previous name must be refused"; fi
expect "REFUSING: policy relay-agent-host-signer"
unchanged_since "$before" 7
run RELAY_AGENT_IAC_PROVISION_MODE=present RELAY_AGENT_HOST_SIGNING_KEY=relay-agent-host-release-2 \
  RELAY_AGENT_HOST_SIGNING_KEY_PREVIOUS="$KEYNAME" || { cat "$work/run.$N" >&2; fail "rename with the previous name"; }
check_policies relay-agent-host-release-2
check_key relay-agent-host-release-2
check_key "$KEYNAME" # the outgoing key is left alone: hosts may still pin it
check_key relay-fleet-policy ed25519
echo "7: key rename -> refused without the previous name, accepted with it; the outgoing key is kept"

# ---- 8. absent mode --------------------------------------------------------------------------------------
fresh_vault
present || { cat "$work/run.$N" >&2; fail "run before teardown"; }
"$PY" - "$STUB_BAO_STATE" <<'PY'
import json, sys
p = sys.argv[1]
s = json.load(open(p, encoding="utf-8"))
for doc in ("relay-agent-iac/pve-sdn", "relay-agent-iac/pve-vm",
            "relay-agent-iac/host-facts", "relay-agent-vm/provider-test", "relay-agent-vm/provider"):
    s["kv"][doc] = {"api_token": "stand-in"}
json.dump(s, open(p, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
before="$(snapshot)" # with neither login
for confirm in "" "yes" "workspaces-destroyed "; do
  seed_logins
  if run RELAY_AGENT_IAC_PROVISION_MODE=absent RELAY_AGENT_HOST_SIGNING_KEY="$KEYNAME" RELAY_AGENT_IAC_ABSENT_CONFIRM="$confirm"; then fail "absent with confirm '$confirm' must be refused"; fi
  expect "REFUSING: absent mode deletes the state passphrases"
  check_closed "absent, refused"
  unchanged_since "$before" "8, but for the two logins"
done
seed_logins
run RELAY_AGENT_IAC_PROVISION_MODE=absent RELAY_AGENT_HOST_SIGNING_KEY="$KEYNAME" RELAY_AGENT_IAC_ABSENT_CONFIRM=workspaces-destroyed ||
  { cat "$work/run.$N" >&2; fail "absent run"; }
[ "$(state 'sorted(s["policies"])')" = "['default', 'root']" ] || fail "absent left a policy: $(state 'sorted(s["policies"])')"
[ "$(state '(s["k8s_roles"], s["token_roles"])')" = "({}, {})" ] || fail "absent left a role"
[ "$(state 'sorted(s["kv"])')" = "['estate/registry']" ] || fail "absent left or removed the wrong documents: $(state 'sorted(s["kv"])')"
check_key "$KEYNAME"
check_key relay-fleet-policy ed25519
run RELAY_AGENT_IAC_PROVISION_MODE=absent RELAY_AGENT_HOST_SIGNING_KEY="$KEYNAME" RELAY_AGENT_IAC_ABSENT_CONFIRM=workspaces-destroyed ||
  { cat "$work/run.$N" >&2; fail "absent is not idempotent"; }
run RELAY_AGENT_IAC_PROVISION_MODE=absent RELAY_AGENT_HOST_SIGNING_KEY="$KEYNAME" RELAY_AGENT_IAC_ABSENT_CONFIRM=workspaces-destroyed-and-signing-key ||
  { cat "$work/run.$N" >&2; fail "absent with the key"; }
[ "$(state 'sorted(s["transit_keys"])')" = "['relay-fleet-policy']" ] || fail "8: the key of the releases goes with that value, and it alone: $(state 'sorted(s["transit_keys"])')"
check_key relay-fleet-policy ed25519
# The Job's next run, with the same value. A list that cannot be read does not say that the key is gone.
run RELAY_AGENT_IAC_PROVISION_MODE=absent RELAY_AGENT_HOST_SIGNING_KEY="$KEYNAME" RELAY_AGENT_IAC_ABSENT_CONFIRM=workspaces-destroyed-and-signing-key ||
  { cat "$work/run.$N" >&2; fail "absent with the key is not idempotent"; }
expect "transit key $KEYNAME is already gone"
expect "transit key relay-fleet-policy: not touched"
if STUB_BAO_FAIL="list -format=json transit/keys" run RELAY_AGENT_IAC_PROVISION_MODE=absent RELAY_AGENT_HOST_SIGNING_KEY="$KEYNAME" \
  RELAY_AGENT_IAC_ABSENT_CONFIRM=workspaces-destroyed-and-signing-key; then fail "8: a list of the keys that cannot be read proves nothing"; fi
if grep -q "already gone" "$work/run.$N"; then fail "8: the key was called gone without a list"; fi
echo "8: absent -> refused without the confirm value, with both logins of the bootstrap closed and nothing else changed; removes roles, policies, documents; the key of the releases only when named, the other never; idempotent, with the key too"

# ---- 9. generation closed --------------------------------------------------------------------------------
fresh_vault
before="$(snapshot)"
for word in false "" True; do
  if present RELAY_AGENT_IAC_STATE_MAY_GENERATE="$word"; then fail "'$word' must not generate a passphrase"; fi
  expect "REFUSING: af/relay-agent-iac/state-encryption-sdn is missing and generation is closed"
  [ "$(state 'sorted(s["kv"])')" = "['estate/registry']" ] || fail "9: a passphrase was written while generation is closed"
done
if grep -q 'tools/random' "$work/argv.log"; then fail "9: a passphrase was generated while generation is closed"; fi
present || { cat "$work/run.$N" >&2; fail "the generating run"; }
before="$(snapshot)"
present RELAY_AGENT_IAC_STATE_MAY_GENERATE=false || { cat "$work/run.$N" >&2; fail "a present passphrase with generation closed"; }
[ "$(snapshot)" = "$before" ] || fail "9: a closed run changed the vault"
"$PY" - "$STUB_BAO_STATE" <<'PY'
import json, sys
p = sys.argv[1]
s = json.load(open(p, encoding="utf-8"))
del s["kv"]["relay-agent-iac/state-encryption-vm"]
json.dump(s, open(p, "w", encoding="utf-8", newline="\n"), indent=1, sort_keys=True)
PY
if present RELAY_AGENT_IAC_STATE_MAY_GENERATE=false; then fail "one missing passphrase must be refused"; fi
expect "REFUSING: af/relay-agent-iac/state-encryption-vm is missing and generation is closed"
[ "$(state 'sorted(s["kv"])')" = "['estate/registry', 'relay-agent-iac/state-encryption-sdn']" ] || fail "9: the lost passphrase was replaced"
echo "9: generation closed -> a present passphrase is left alone; a missing one is refused and never replaced"

# ---- 10. the two logins of the bootstrap -----------------------------------------------------------------
# The line that step 3 of docs/runbooks/relay-agent-bootstrap.md, "The two logins", has the reader look for.
closed_says="$(sed -n 's/^ *- its log has the line `\(.*\)`\. .*/\1/p' "$here/../../docs/runbooks/relay-agent-bootstrap.md")"
[ -n "$closed_says" ] || fail "10: the runbook names no line for the closing"
fresh_vault
for time in "" closed "$(in_hours -0.01)" 2020-01-01T00:00:00Z; do
  seed_logins
  present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$time" || { cat "$work/run.$N" >&2; fail "10: '$time' closes, and the run goes on"; }
  expect "bootstrap logins: closed"
  check_closed "the time '$time'"
  check_roles
done
for time in open yes "$(in_hours 12.1)" 2999-01-01T00:00:00Z 2026-12-27 "2026-12-27 02:00:00" 2026-12-27T24:00:00Z \
  2026-12-27T02:00:00+02:00 "$(in_hours 1 | tr -d Z)" "$(in_hours 1) " "x$(in_hours 1)" "\$(date)"; do
  seed_logins
  before="$(state 's["policies"], s["kv"]')"
  if present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$time"; then fail "10: '$time' must be refused"; fi
  expect "REFUSING: RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL is neither"
  check_closed "the time '$time'"
  [ "$(state 's["policies"], s["kv"]')" = "$before" ] || fail "10: a refused time changed something else"
done
check_open() {
  [ "$(state 's["token_roles"]')" = "{}" ] || fail "10: a token role is there"
  short_login_is relay-agent-iac-bootstrap relay-agent-bootstrap relay-agent-bootstrap 0
  short_login_is relay-agent-release-key-read relay-agent-bootstrap relay-agent-bootstrap 1
}
seed_logins # with a second policy and 24 hours: what is written is whole, and not what was there
soon="$(in_hours 11.9)"
present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$soon" || { cat "$work/run.$N" >&2; fail "10: an open time"; }
check_open
expect "auth/kubernetes/role/relay-agent-iac-bootstrap OPEN until $soon"
# What the runbook tells the reader to look for after the closing is said by a closing run, and not by this one.
if grep -qF "$closed_says" "$work/run.$N"; then fail "10: the run that opens says what the runbook reads as closed"; fi
[ "$(state 'len(s["k8s_roles"])')" = 8 ] || fail "10: another role was written"
present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$soon" || { cat "$work/run.$N" >&2; fail "10: the same open time again"; }
check_open
# A day later the Job runs again with the value that is still in git.
present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$soon" STUB_DATE_LATER=86400 || { cat "$work/run.$N" >&2; fail "10: the time that has passed since"; }
expect "is past"
check_closed "a day later"
# A time that is too far away is refused, and the Job knows no merge: a day later the same value opens. The runbook says so.
far="$(in_hours 30)"
if present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$far"; then fail "10: 30 hours ahead must be refused"; fi
expect "a time that is too far away today opens them at a later run"
check_closed "30 hours ahead"
present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$far" STUB_DATE_LATER=86400 || { cat "$work/run.$N" >&2; fail "10: the same time a day later"; }
check_open
present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL=closed || { cat "$work/run.$N" >&2; fail "10: closing"; }
grep -qF "$closed_says" "$work/run.$N" || { cat "$work/run.$N" >&2; fail "10: a closing run does not say what the runbook reads: $closed_says"; }
check_closed "the closing merge"
# Closing, cut off between the two deletions or refused at one of them: red, and the next run ends it.
for gone in $LOGINS; do
  present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$soon" || fail "10: open again"
  if STUB_BAO_FAIL="delete auth/kubernetes/role/$gone" present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL=closed; then fail "10: a login that is still there must make the Job red"; fi
  expect "THE BOOTSTRAP IS NOT CLOSED. Still there, or not to be looked for: auth/kubernetes/role/$gone\$"
  [ "$(state 'sorted(s["k8s_roles"])[-1:] + [len(s["k8s_roles"])]')" = "['$gone', 7]" ] || [ "$(state "('$gone' in s['k8s_roles'], len(s['k8s_roles']))")" = "(True, 7)" ] ||
    fail "10: the other login must be gone: $(state 'sorted(s["k8s_roles"])')"
  present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL=closed || { cat "$work/run.$N" >&2; fail "10: closing when one is gone already"; }
  check_closed "the run after an interruption"
  present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL=closed || fail "10: closing what is closed"
  check_closed "the second closing"
done
present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$soon" || fail "10: open again"
if STUB_BAO_FAIL="list -format=json auth/kubernetes/role" present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL=closed; then fail "10: a list that cannot be read proves nothing"; fi
expect "THE BOOTSTRAP IS NOT CLOSED"
# Opening that fails at the second login leaves neither.
if STUB_BAO_FAIL="write auth/kubernetes/role/relay-agent-release-key-read" present RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL="$soon"; then fail "10: a login that cannot be written must make the Job red"; fi
expect "closing them again"
check_closed "a failed opening"
if grep -q '"token", "create"\|auth/token/create\|auth/kubernetes/login' "$work/argv.log"; then fail "10: the Job made a token"; fi
echo "10: the logins of the bootstrap -> only while the time is to come and at most twelve hours away, both or neither; closed at every other run, seen to be gone, red when not"

# ---- 11. the way back, with former Jobs that are made here -------------------------------------------------
# The one of main is asked with `back`, and on main itself it is the same Job. So what `back` sees is shown with the gate's policy and login, the
# smallest ones: a former Job gives the policy a right more and knows the form of this commit as a later one.
former() { # <an edit>... ; the Job of this commit with these edits
  "$PY" - "$(native "$manifest")" "$(native "$work/former.yaml")" "$@" <<'PY' || fail "11: the former Job cannot be made"
import sys
source, out, *names = sys.argv[1:]
POLICY = """bao policy write "$GATE_POLICY" - <<'EOF'\n"""
ONE, TWO = ("""    path "af/data/relay-agent-vm/provider-test" { capabilities = [%s] }\n""" % rights for rights in ('"read"', '"read", "list"'))
LOGIN = "write_role af-app-relay-agent-vm-gate relay-agent-gate-eso relay-agent-gate"
EDITS = {
    "another form": [
        ("""GATE_DESIRED="$GATE_BASELINE"\n""", """GATE_LATER="$GATE_BASELINE"
    GATE_BASELINE='path"af/data/relay-agent-vm/provider-test"{capabilities=["read","list"]}'
    GATE_DESIRED="$GATE_BASELINE"\n"""),
        ("""guard "$GATE_POLICY" "$GATE_BASELINE" "$GATE_DESIRED"\n""", """guard "$GATE_POLICY" "$GATE_BASELINE" "$GATE_DESIRED" "$GATE_LATER"\n"""),
        (POLICY + ONE, POLICY + TWO)],
    "a policy that is there is left": [
        (POLICY, """{ if bao policy read "$GATE_POLICY" >/dev/null 2>&1; then cat >/dev/null; else bao policy write "$GATE_POLICY" -; fi; } <<'EOF'\n"""),
        ("""verify_policy "$GATE_POLICY" "$GATE_DESIRED"\n""", "\n")],
    "a login that is there is left": [
        (LOGIN + "\n", f"bao read -field=token_policies auth/kubernetes/role/af-app-relay-agent-vm-gate >/dev/null 2>&1 || {LOGIN}-before\n")],
}
text = open(source, encoding="utf-8").read()
for old, new in (edit for name in names for edit in EDITS[name]):
    if text.count(old) != 1:
        sys.exit(f"there {text.count(old)} times and not once: {old}")
    text = text.replace(old, new)
open(out, "w", encoding="utf-8", newline="\n").write(text)
PY
}
former "another form"
(way_back "$work/former.yaml") >"$work/said" 2>&1 || { cat "$work/said" >&2; fail "11: a former Job that writes its own form over the newer one is a way back"; }
former "another form" "a policy that is there is left"
if (way_back "$work/former.yaml") >"$work/said" 2>&1; then fail "11: a former Job that leaves the newer policy must be red"; fi
grep -q "^policies/af-app-relay-agent-vm-gate: .*runs, and does not bring the vault back" <<<"$(tr '\n' ' ' <"$work/said")" || { cat "$work/said" >&2; fail "11: another reason for the policy"; }
former "a login that is there is left"
if (way_back "$work/former.yaml") >"$work/said" 2>&1; then fail "11: a former Job that leaves the newer login must be red"; fi
grep -q "^k8s_roles/af-app-relay-agent-vm-gate: .*runs, and does not bring the vault back" <<<"$(tr '\n' ' ' <"$work/said")" || { cat "$work/said" >&2; fail "11: another reason for the login"; }
echo "11: the way back -> open when the former Job writes its own policies and logins over the newer ones; red when it leaves one of them"

echo "test-relay-agent-iac-provision: OK (stand-in bao first on PATH; input refusals, mount guards, byte-for-byte policies, single-binding roles, passphrase never in argv, drift, rename, teardown)"
