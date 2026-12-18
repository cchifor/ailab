# Runbook: the llm-router Claude session key

The router encrypts Claude session checkpoints with `ROUTER_SESSION_KEY`: 32 random bytes as 64 hex digits. Its live
home is OpenBao `af/llm-router/claude-sessions`, field `session_key`. ESO projects it into Secret
`llm-router/llm-router-sessions`, key `session-key`, for the router container only (ailab #2437). Its escrow is the
estate seed `af/estate/llm-router-sessions`, field `session_key` (owner decision, 2026-12-18), restored by the
`openbao-estate-provision` Job ([openbao-estate-credentials.md](openbao-estate-credentials.md)).

**The value is never displayed, typed, written to a disk outside sops, or passed as an argument.** It is generated
inside OpenBao and only travels through pipes between `bao`, `sops` and the editor shim below. The breakglass token is
an inline environment prefix, never exported or echoed, as in the estate reading ceremony
([openbao-estate-credentials.md § Reading a value](openbao-estate-credentials.md#reading-a-value-operator-ceremony)).
Use that page's TLS setup (`BAO_ADDR`, `BAO_TLS_SERVER_NAME`) for every `bao` command here.

```bash
set -o pipefail
bt() { kubectl --context admin@ai -n openbao get secret openbao-breakglass-token -o jsonpath='{.data.root_token}' | base64 -d; }
# A hash prefix, the only form a value is ever compared in. It fails, printing NOT-A-KEY, unless its input is exactly
# 64 lowercase hex digits, so a failed or empty read can never produce a matching prefix.
h() { local v; v="$(cat)" || return 1; v="${v%$'\n'}"
      if [[ "$v" =~ ^[0-9a-f]{64}$ ]]; then printf '%s' "$v" | sha256sum | cut -c1-16; else echo NOT-A-KEY; return 1; fi; }
```

Run every block below in a bash with `set -o pipefail` (as above). Accept a check only if each command exits 0.

## 1. Generate inside OpenBao and write the live path

**First time only.** After a vault wipe, never run this step: it would create a new key that differs from the escrow
and make every existing checkpoint unreadable. Wait for the estate Job's `estate provision complete`, then use
[After a vault wipe](#after-a-vault-wipe). The block refuses by itself if the seed file in this checkout already holds
`llm-router-sessions.json` (key names are plain text in a sops file, so this works even on an empty vault), if an
escrowed key exists in OpenBao, or if it cannot confirm that none does. Run it from the root of a current main
checkout.

```bash
( set -euo pipefail
  seeds=kubernetes/apps/infrastructure/security/openbao/estate-seeds.sops.yaml
  [ -f "$seeds" ] || { echo "refusing: run from the root of a current main checkout" >&2; exit 1; }
  if grep -qE '^[[:space:]]+llm-router-sessions\.json:' "$seeds"; then
    echo "refusing: the estate seed already holds llm-router-sessions.json (see After a vault wipe)" >&2; exit 1
  fi
  if BAO_TOKEN="$(bt)" bao kv metadata get -mount=af estate/llm-router-sessions >/dev/null 2>&1; then
    echo "refusing: af/estate/llm-router-sessions exists; this step is first-time only (see After a vault wipe)" >&2; exit 1
  fi
  err="$(BAO_TOKEN="$(bt)" bao kv metadata get -mount=af estate/llm-router-sessions 2>&1 >/dev/null || true)"
  case "$err" in *"No value found"*) ;; *) echo "refusing: cannot confirm that no escrowed key exists" >&2; exit 1 ;; esac
  k="$(BAO_TOKEN="$(bt)" bao write -field=random_bytes sys/tools/random/32 format=hex)"
  k="${k%$'\n'}"
  [[ "$k" =~ ^[0-9a-f]{64}$ ]] || { echo "refusing: generation failed or returned no 64-hex value" >&2; exit 1; }
  printf '%s' "$k" | BAO_TOKEN="$(bt)" bao kv put -mount=af -cas=0 llm-router/claude-sessions session_key=- >/dev/null
  echo "written"
)
```

- `sys/tools/random/32 format=hex` returns 32 random bytes as 64 hex digits from OpenBao itself. The value is held
  in a variable of this subshell only, checked before anything is written, and handed to `bao` on stdin by `printf`,
  a shell builtin, so it reaches no argv. The subshell ends with it.
- `session_key=-` reads the value from stdin. `-cas=0` refuses if the path already exists, so a key that is in use is
  never overwritten. On refusal, stop: rotation is its own change (below). Without `written`, nothing was stored.
- The escrow check reads only metadata (versions and times, never a value). Any answer other than OpenBao's
  `No value found` for that path, such as a TLS or permission error, refuses too.
- Check the shape and record only the version, never the value:

  ```bash
  BAO_TOKEN="$(bt)" bao kv get -mount=af -field=session_key llm-router/claude-sessions | tr -d '\n' | grep -cE '^[0-9a-f]{64}$'   # 1
  BAO_TOKEN="$(bt)" bao kv metadata get -mount=af llm-router/claude-sessions | grep -E 'current_version|created_time'
  ```

## 2. Escrow it in the estate seed

From the **main checkout** (a stale `.sops.yaml` caused the 2026-08-31 plaintext near-miss), on this change's branch:

```bash
git fetch origin && git switch ops/llm-router-session-key-escrow-20261218 && git pull --ff-only
export SOPS_AGE_KEY_FILE="$(pwd)/kubernetes/infra/_out/age.agekey"
SEEDS=kubernetes/apps/infrastructure/security/openbao/estate-seeds.sops.yaml
```

sops `edit` runs `$EDITOR` on a decrypted temp file (sops shlex-splits `EDITOR` and appends that file as the last
argument). The shim reads the value from its stdin and adds exactly one new `stringData` key. It refuses, and sops
then writes nothing, if the key exists, the value is not 64 lowercase hex digits, or the result would differ from the
original document plus that one key. `TMPDIR=/dev/shm` keeps the decrypted file in memory.

```bash
cat > /dev/shm/estate-seed-add.py <<'PY'
import json, re, sys
import yaml


def main(key, field, path):
    if not re.fullmatch(r"[a-z0-9-]+\.json", key):
        return "refusing: %r is not a seed key" % key
    value = sys.stdin.read()
    value = value[:-1] if value.endswith("\n") else value
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        return "refusing: expected 64 lowercase hex digits on stdin"
    src = open(path, encoding="utf-8").read()
    before = yaml.safe_load(src)
    data = before.get("stringData") or {}
    if key in data:
        return "refusing: %s already exists (rotation is a separate change)" % key
    lines = src.split("\n")
    starts = [n for n, ln in enumerate(lines) if re.match(r"^stringData:\s*$", ln)]
    if len(starts) != 1:
        return "refusing: %d stringData blocks" % len(starts)
    end = starts[0] + 1
    while end < len(lines) and (not lines[end].strip() or lines[end].startswith((" ", "\t"))):
        end += 1
    last = end - 1
    while last > starts[0] and not lines[last].strip():
        last -= 1
    child = re.match(r"^(\s+)\S", lines[starts[0] + 1]) if starts[0] + 1 < len(lines) else None
    indent = child.group(1) if child else "    "
    lines.insert(last + 1, indent + key + ": " + json.dumps(json.dumps({field: value})))
    out = "\n".join(lines)
    out += "" if out.endswith("\n") else "\n"
    want = dict(before, stringData=dict(data, **{key: json.dumps({field: value})}))
    if yaml.safe_load(out) != want:
        return "refusing: the edit would change more than this one key"
    open(path, "w", encoding="utf-8", newline="\n").write(out)
    print("%s: %s len %d" % (key, field, len(value)), file=sys.stderr)
    return 0


try:
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[-1]))
except Exception as e:                       # never echo a parser's view of the plaintext
    sys.exit("refusing: %s" % type(e).__name__)
PY
BAO_TOKEN="$(bt)" bao kv get -mount=af -field=session_key llm-router/claude-sessions \
  | TMPDIR=/dev/shm EDITOR="python3 /dev/shm/estate-seed-add.py llm-router-sessions.json session_key" \
    sops --config .sops.yaml edit "$SEEDS"
rm -f /dev/shm/estate-seed-add.py
git diff --stat          # only $SEEDS: one new ENC[...] key plus the sops mac and lastmodified
```

Commit it on this branch (`Escrow the llm-router session key in the estate seed`) and push. **Merge the seed and the
`MATRIX` line together** (this change): the provision Job fails closed on a matrix entry the seed does not restore.
Converge at once:

```bash
kubectl --context admin@ai -n openbao delete job openbao-estate-provision
flux --context admin@ai -n flux-system reconcile kustomization openbao --with-source
kubectl --context admin@ai -n openbao logs job/openbao-estate-provision | tail -3   # "estate provision complete"
```

## 3. Verify by hash only

Each command must exit 0 and print a 16-hex prefix (never `NOT-A-KEY`), and the three prefixes must be equal:

```bash
BAO_TOKEN="$(bt)" bao kv get -mount=af -field=session_key llm-router/claude-sessions | h
BAO_TOKEN="$(bt)" bao kv get -mount=af -field=session_key estate/llm-router-sessions | h
sops --config .sops.yaml -d --extract '["stringData"]["llm-router-sessions.json"]' "$SEEDS" \
  | python3 -c 'import json,sys; sys.stdout.write(json.load(sys.stdin)["session_key"])' | h
```

## 4. Then ailab #2437, then session storage

1. Re-check #2437: approved by both bots, green, current with main (a merge of main keeps the approvals).
2. Announce the roll: #2437 changes the router's env, adds two memory-backed volumes and sets memory to 3072Mi
   request and 4352Mi limit, so the single replica restarts (about 75 s).
3. Merge it and follow its rollout section: the OpenBao provision Job completes, the ExternalSecret is Ready with a
   refresh time after step 1, and the projected Secret matches:

   ```bash
   kubectl --context admin@ai -n llm-router get secret llm-router-sessions -o jsonpath='{.data.session-key}' | base64 -d | h
   ```

   The router pod is Ready with "57 of 57 saved plugins active".
4. Switch on session storage last: #301 step 4 (`provider-claude` `sessionStorage: true`) with its probe and watch.

## After a vault wipe

The estate Job restores `af/estate/llm-router-sessions` only. Copy it back to the live path, create-only, then check
the hashes as in step 3:

```bash
( set -euo pipefail
  k="$(BAO_TOKEN="$(bt)" bao kv get -mount=af -field=session_key estate/llm-router-sessions)"
  k="${k%$'\n'}"
  [[ "$k" =~ ^[0-9a-f]{64}$ ]] || { echo "refusing: the escrow read failed or is not a 64-hex key" >&2; exit 1; }
  printf '%s' "$k" | BAO_TOKEN="$(bt)" bao kv put -mount=af -cas=0 llm-router/claude-sessions session_key=- >/dev/null
  echo "restored"
)
```

If `-cas=0` refuses, the live path already exists (restored or recreated earlier): do not overwrite it. Compare the
two hash prefixes as in step 3; if they differ, stop and treat it as a rotation decision, since overwriting would make
checkpoints written with the live key unreadable.

## Rotation and removal

Rotation is its own change: a new key cannot read checkpoints written with the old one, so those sessions fall back
to client replay. Change the live path and the seed in one change, with every router replica restarted on the same
key. To remove the key, switch session storage off first; the router then uses native replay.
